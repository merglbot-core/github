# frozen_string_literal: true

# Project only executable workflow structure; never execute the YAML.
require 'date'
require 'digest'
require 'json'
require 'time'
require 'yaml'

def statically_disabled?(condition)
  return true if condition == false
  return false unless condition.is_a?(String)

  normalized = condition.strip
  normalized.match?(/\A(?:false|\$\{\{\s*false\s*\}\})\z/i)
end

def probe(body)
  workflow = YAML.safe_load(body, permitted_classes: [], permitted_symbols: [], aliases: false)
  raise 'invalid_workflow' unless workflow.is_a?(Hash)

  # Psych follows YAML 1.1 and reads the unquoted GitHub key `on` as true.
  on = workflow.key?('on') ? workflow['on'] : workflow[true]
  triggers = case on
             when String then [on]
             when Array then on
             when Hash then on.keys
             else raise 'invalid_workflow'
             end
  raise 'invalid_workflow' if triggers.empty? || triggers.any? { |value| !value.is_a?(String) || value.empty? }

  jobs = workflow['jobs']
  raise 'invalid_workflow' unless jobs.is_a?(Hash) && !jobs.empty?

  step_uses = []
  job_uses = []
  jobs.each_value do |job|
    raise 'invalid_workflow' unless job.is_a?(Hash)
    next if statically_disabled?(job['if'])

    if job.key?('uses')
      raise 'invalid_workflow' unless job['uses'].is_a?(String)

      job_uses << job['uses']
    end
    steps = job.fetch('steps', [])
    raise 'invalid_workflow' unless steps.is_a?(Array)

    steps.each do |step|
      raise 'invalid_workflow' unless step.is_a?(Hash)
      next if statically_disabled?(step['if'])
      next unless step.key?('uses')

      raise 'invalid_workflow' unless step['uses'].is_a?(String)

      step_uses << step['uses']
    end
  end
  { triggers: triggers, step_uses: step_uses, job_uses: job_uses }
end

# Workflow projection and report publication share this scanner entry point.
module ReportPublication
  LATEST = 'latest.json'
  HISTORY = 'history.jsonl'
  LOCK = '.report.lock'
  JOURNAL = '.report-journal'
  JOURNAL_STAGE = '.report-journal.pending'
  LATEST_STAGE = '.report-latest.pending'
  REPORT_FILES = [LATEST, HISTORY, LOCK, JOURNAL, JOURNAL_STAGE, LATEST_STAGE].freeze
  HISTORY_END_OFFSET = 'history_end_offset'
  MAX_BYTES = 64 * 1024 * 1024
  # Allow the journal to store the staged length and SHA-256 without reducing the report limit.
  JOURNAL_INTEGRITY_BYTES = 128
  SCOPE_MAX_BYTES = 64 * 1024
  OPEN_SAFE = File::NOFOLLOW | File::NONBLOCK
  # Darwin sys/acl.h: write/add, delete, append, delete_child, metadata, ACL and owner.
  ACL_MUTATION_MASK = [2, 4, 5, 6, 8, 10, 12, 13].reduce(0) { |mask, bit| mask | (1 << bit) }

  module_function

  def macos_acl
    @macos_acl ||= begin
      require 'fiddle/import'

      Module.new do
        extend Fiddle::Importer
        dlload Fiddle::Handle::DEFAULT
        extern 'void* acl_get_link_np(const char*, int)'
        extern 'int acl_valid(void*)'
        extern 'int acl_get_entry(void*, int, void*)'
        extern 'int acl_get_tag_type(void*, void*)'
        extern 'int acl_get_permset_mask_np(void*, void*)'
        extern 'int acl_free(void*)'
      end
    end
  end

  def assert_safe_acl(paths)
    return unless RUBY_PLATFORM.include?('darwin')

    api = macos_acl
    entry = Fiddle::Pointer.malloc(Fiddle::SIZEOF_VOIDP, Fiddle::RUBY_FREE)
    tag = Fiddle::Pointer.malloc(Fiddle::SIZEOF_INT, Fiddle::RUBY_FREE)
    permissions = Fiddle::Pointer.malloc(8, Fiddle::RUBY_FREE)
    paths.each do |path|
      acl = api.acl_get_link_np(path, 0x100) # ACL_TYPE_EXTENDED
      if acl.null?
        # Darwin also returns ENOENT for a missing path. Verify the object still exists.
        raise 'report_acl_unverified' unless Fiddle.last_error == Errno::ENOENT::Errno

        File.lstat(path)
        next
      end

      begin
        raise 'report_acl_unverified' unless api.acl_valid(acl).zero?

        entry_id = 0 # ACL_FIRST_ENTRY
        loop do
          unless api.acl_get_entry(acl, entry_id, entry).zero?
            raise 'report_acl_unverified' unless Fiddle.last_error == Errno::EINVAL::Errno

            break # End of a validated Darwin ACL.
          end
          raise 'report_acl_unverified' unless api.acl_get_tag_type(entry.ptr, tag).zero?

          case tag[0, Fiddle::SIZEOF_INT].unpack1('i!')
          when 1 # ACL_EXTENDED_ALLOW
            raise 'report_acl_unverified' unless api.acl_get_permset_mask_np(entry.ptr, permissions).zero?
            raise 'unsafe_report_acl' unless (permissions[0, 8].unpack1('Q') & ACL_MUTATION_MASK).zero?
          when 2 # ACL_EXTENDED_DENY
            # A denial cannot grant permission beyond the mode bits.
          else
            raise 'report_acl_unverified'
          end

          entry_id = -1 # ACL_NEXT_ENTRY
        end
      ensure
        api.acl_free(acl)
      end
    end
  end

  def inode(stat)
    stat && [stat.dev, stat.ino]
  end

  def checked_stat(path)
    stat = File.lstat(path)
    unless stat.file? && stat.nlink == 1 && stat.uid == Process.euid && (stat.mode & 0o022).zero?
      raise 'unsafe_report_file'
    end

    stat
  rescue Errno::ENOENT
    nil
  end

  def assert_isolated(isolation, files: REPORT_FILES, opened: [])
    return unless isolation

    # The scanner validates paths and passes the identity of its approved input.
    # Check the actual files at the write boundary, including open descriptors.
    scope_identity, scheduled = isolation
    scheduled_identities = REPORT_FILES.map do |name|
      begin
        inode(File.stat(File.join(scheduled, name)))
      rescue Errno::ENOENT
        nil
      end
    end.compact
    local_identities = files.map { |name| inode(checked_stat(name)) }.compact + opened.map { |file| inode(file.stat) }
    if scheduled_identities.include?(scope_identity) || local_identities.include?(scope_identity)
      raise 'installation_scope_report_alias'
    end
    raise 'output_must_be_isolated' unless (local_identities & scheduled_identities).empty?
  end

  def assert_destination(path, expected)
    directory = File.lstat(path)
    return if directory.directory? && inode(directory) == expected && inode(File.stat('.')) == expected

    raise 'report_directory_changed'
  rescue Errno::ENOENT, Errno::ENOTDIR
    raise 'report_directory_changed'
  end

  def assert_report_files_acl
    assert_safe_acl(REPORT_FILES.select { |file| checked_stat(file) })
  end

  def file_revision(stat)
    return unless stat

    times = [stat.mtime, stat.ctime].map { |time| time.to_i * 1_000_000_000 + time.nsec }
    [stat.dev, stat.ino, stat.size, *times].map(&:to_s)
  end

  def assert_scope_snapshot(scope)
    return unless scope

    path = scope.fetch(:path)
    expected = scope.fetch(:revision)
    File.open(path, File::RDONLY | File::NONBLOCK) do |file|
      stat = file.stat
      unless stat.file? && stat.size <= SCOPE_MAX_BYTES && file_revision(stat) == expected
        raise 'invalid_installation_scope'
      end

      content = file.read(SCOPE_MAX_BYTES + 1) || ''
      unless content.bytesize == stat.size && Digest::SHA256.hexdigest(content) == scope.fetch(:digest) &&
             file_revision(file.stat) == expected && file_revision(File.stat(path)) == expected
        raise 'invalid_installation_scope'
      end
    end
  rescue SystemCallError
    raise 'invalid_installation_scope'
  end

  def sync_directory
    File.open('.', File::RDONLY, &:fsync)
  end

  def rename_durably(source, destination)
    File.rename(source, destination)
    sync_directory
  end

  def assert_file_identities(expected, error = 'report_transaction_unverified')
    raise error unless expected.all? { |name, identity| inode(checked_stat(name)) == identity }
  end

  def assert_lock(identity)
    assert_file_identities({ LOCK => identity }, 'report_lock_changed')
  end

  def assert_file_revision(path, expected, error)
    raise error unless file_revision(checked_stat(path)) == expected
  end

  def remove_journal(expected, journal_revision, destination)
    assert_file_identities(expected)
    assert_file_revision(JOURNAL, journal_revision, 'report_transaction_unverified')
    assert_destination(*destination)
    File.unlink(JOURNAL)
    sync_directory
  end

  def bounded(bytes, limit = MAX_BYTES)
    raise 'report_too_large' if bytes.bytesize > limit

    bytes
  end

  def read_report_file(path, expected, limit: MAX_BYTES, revision_error: 'report_files_changed')
    revision = file_revision(expected)
    File.open(path, File::RDONLY | OPEN_SAFE) do |file|
      raise revision_error unless file_revision(file.stat) == revision

      bytes = bounded(file.read(limit + 1) || '', limit)
      unless file_revision(file.stat) == revision && file_revision(checked_stat(path)) == revision
        raise revision_error
      end

      bytes
    end
  end

  def durable_stage(path, bytes, lock_identity, limit: MAX_BYTES)
    bounded(bytes, limit)
    assert_lock(lock_identity)
    File.open(path, File::WRONLY | File::CREAT | File::EXCL | OPEN_SAFE, 0o600) do |file|
      assert_lock(lock_identity)
      raise 'report_write_incomplete' unless file.write(bytes) == bytes.bytesize
      file.flush
      file.fsync
      inode(file.stat)
    end
  end

  def remove_if_present(path, lock_identity)
    return unless checked_stat(path)

    assert_lock(lock_identity)
    File.unlink(path)
  end

  def verify_tail(history, end_offset)
    return if end_offset.zero?

    start = [0, end_offset - MAX_BYTES - 1].max
    history.seek(start)
    length = end_offset - start
    tail = history.read(length)
    raise 'invalid_history_tail' unless tail && tail.bytesize == length && tail.end_with?("\n")

    row_end = tail.bytesize - 1
    separator = row_end.positive? ? tail.rindex("\n", row_end - 1) : nil
    row_start = (separator || -1) + 1
    raise 'invalid_history_tail' if row_end - row_start + 1 >= MAX_BYTES

    row = JSON.parse(tail.byteslice(row_start..row_end))
    raise 'invalid_history_tail' unless row.is_a?(Hash)

    row
  rescue JSON::ParserError
    raise 'invalid_history_tail'
  end

  def scan_started_at(value)
    raise 'invalid_report_timestamp' unless value.is_a?(String)

    date = /\A(\d{4})-(\d{2})-(\d{2})T
             (?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d(?:\.\d+)?
             (?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)\z/x.match(value)
    unless date && Date.valid_date?(*date.captures.map(&:to_i), Date::GREGORIAN)
      raise 'invalid_report_timestamp'
    end

    Time.iso8601(value)
  rescue ArgumentError
    raise 'invalid_report_timestamp'
  end

  def report_history_row(report)
    raise TypeError, 'invalid_report_shape' unless report.is_a?(Hash)

    at = report.fetch('at')
    scan_started_at(at)

    status = report.fetch('status')
    swept = report.fetch('repos_swept')
    active = report.fetch('repos_active')
    conflicts = report.fetch('conflicts')
    unswept = report.fetch('unswept')
    unless status.is_a?(String) && !status.empty? &&
           [swept, active].all? { |count| count.is_a?(Integer) && count >= 0 } &&
           conflicts.is_a?(Array) && conflicts.all? { |entry| entry.is_a?(Hash) && entry['repo'].is_a?(String) } &&
           unswept.is_a?(Array) && unswept.all? { |entry| entry.is_a?(String) }
      raise TypeError, 'invalid_report_shape'
    end

    {
      'at' => at, 'status' => status, 'swept' => swept, 'active' => active,
      'conflicts' => conflicts.map { |entry| entry.fetch('repo') }, 'unswept' => unswept.length
    }
  end

  def verify_alignment(history, end_offset = history.size, latest_stat:, require_offset: false)
    tail = verify_tail(history, end_offset)
    latest = latest_stat && JSON.parse(read_report_file(LATEST, latest_stat))
    expected = latest_stat && report_history_row(latest)
    raise 'report_history_mismatch' unless tail == expected
    if latest && (require_offset || latest.key?(HISTORY_END_OFFSET))
      raise 'report_history_mismatch' unless latest[HISTORY_END_OFFSET] == end_offset.to_s
    end

    latest
  rescue JSON::ParserError, KeyError, TypeError, NoMethodError
    raise 'report_history_mismatch'
  end

  def history_prefix_sha256(history, length)
    digest = Digest::SHA256.new
    history.seek(0)
    until length.zero?
      chunk = history.read([length, 64 * 1024].min)
      raise 'report_history_changed' unless chunk && !chunk.empty?

      digest.update(chunk)
      length -= chunk.bytesize
    end
    digest.hexdigest
  end

  def verify_report_payload(path, identity, length, digest)
    stat = checked_stat(path)
    unless stat && inode(stat) == identity && stat.size == length
      raise 'report_transaction_unverified'
    end
    bytes = read_report_file(path, stat, revision_error: 'report_transaction_unverified')
    unless bytes.bytesize == length && Digest::SHA256.hexdigest(bytes) == digest
      raise 'report_transaction_unverified'
    end

    [bytes, file_revision(stat)]
  end

  def verify_staged_report(record, end_offset, row)
    bytes, = verify_report_payload(LATEST_STAGE, record.fetch('new_latest'),
                                   record.fetch('latest_size'), record.fetch('latest_sha256'))
    staged = JSON.parse(bytes)
    unless staged.is_a?(Hash) && staged[HISTORY_END_OFFSET] == end_offset.to_s &&
           (JSON.generate(report_history_row(staged)) + "\n").b == row
      raise 'report_transaction_unverified'
    end
  rescue JSON::ParserError, KeyError, TypeError, NoMethodError
    raise 'report_transaction_unverified'
  end

  def verify_journal_payload(path, identity, expected)
    stat = checked_stat(path)
    raise 'report_transaction_unverified' unless stat && inode(stat) == identity

    payload = read_report_file(path, stat, limit: MAX_BYTES + JOURNAL_INTEGRITY_BYTES,
                               revision_error: 'report_transaction_unverified')
    raise 'report_transaction_unverified' unless payload.b == expected.b

    file_revision(stat)
  end

  def recovery_tail(history, offset, row, prefix_sha256)
    size = history.size
    raise 'report_history_changed' unless size.between?(offset, offset + row.bytesize)
    raise 'report_history_changed' unless prefix_sha256 == history_prefix_sha256(history, offset)

    history.seek(offset)
    length = size - offset
    appended = history.read(length)
    raise 'report_history_changed' unless appended && appended.bytesize == length && history.size == size

    appended
  end

  def promote_staged_report(stage_revision, history_revision, bindings, destination, scope, journal_revision: nil)
    assert_scope_snapshot(scope)
    assert_file_identities(bindings, 'report_files_changed')
    assert_file_revision(HISTORY, history_revision, 'report_history_changed')
    assert_file_revision(LATEST_STAGE, stage_revision, 'report_files_changed')
    assert_file_revision(JOURNAL, journal_revision, 'report_transaction_unverified') if journal_revision
    assert_destination(*destination)

    rename_durably(LATEST_STAGE, LATEST)
  end

  def recover(history, lock_identity, destination, expected_journal: nil, expected_payload: nil)
    assert_destination(*destination)
    assert_lock(lock_identity)
    journal_stat = checked_stat(JOURNAL)
    if expected_journal && inode(journal_stat) != expected_journal
      raise 'report_transaction_unverified'
    end
    return unless journal_stat

    journal_revision = file_revision(journal_stat)
    payload = read_report_file(JOURNAL, journal_stat, limit: MAX_BYTES + JOURNAL_INTEGRITY_BYTES,
                               revision_error: 'report_transaction_unverified')
    raise 'report_transaction_unverified' if expected_payload && payload != expected_payload

    record = JSON.parse(payload)
    offset = record.fetch('offset')
    row = record.fetch('row')
    latest_size = record['latest_size']
    latest_sha256 = record['latest_sha256']
    unless record.fetch('version').eql?(2) && offset.is_a?(Integer) && offset >= 0 &&
           row.is_a?(String) && row.end_with?("\n") && inode(history.stat) == record.fetch('history') &&
           latest_size.is_a?(Integer) && latest_size.between?(1, MAX_BYTES) &&
           latest_sha256.is_a?(String) && latest_sha256.match?(/\A[0-9a-f]{64}\z/)
      raise 'invalid_report_journal'
    end
    row = row.b

    prefix_sha256 = record.fetch('prefix_sha256')
    appended = recovery_tail(history, offset, row, prefix_sha256)
    latest_stat = checked_stat(LATEST)
    latest = inode(latest_stat)
    stage = inode(checked_stat(LATEST_STAGE))
    bindings = { HISTORY => inode(history.stat), JOURNAL => inode(journal_stat),
                 LATEST => latest, LATEST_STAGE => stage, LOCK => lock_identity }
    rolled_back = latest == record.fetch('old_latest')
    if rolled_back
      verify_alignment(history, offset, require_offset: true, latest_stat: latest_stat)
      # A missing stage may be discarded when the committed history is intact
      # and no bytes need to be removed.
      if !appended.empty? || stage
        # A live rollback already knows the intended row from its own journal.
        if expected_payload
          raise 'report_transaction_unverified' unless stage == record.fetch('new_latest')
        else
          verify_staged_report(record, offset + row.bytesize, row)
        end
        bindings[LATEST_STAGE] = record.fetch('new_latest')
      end

      unless appended.empty?
        raise 'report_transaction_unverified' unless row.start_with?(appended)

        assert_file_identities(bindings)
        unless recovery_tail(history, offset, row, prefix_sha256) == appended
          raise 'report_history_changed'
        end
        assert_file_identities(bindings)
        assert_file_revision(JOURNAL, journal_revision, 'report_transaction_unverified')
        assert_destination(*destination)
        history.truncate(offset)
      end
    elsif latest != record.fetch('new_latest') || appended != row || stage
      raise 'report_transaction_unverified'
    end
    history.flush
    # A prior recovery may have truncated successfully but failed its fsync.
    history.fsync
    verify_alignment(history, require_offset: true, latest_stat: latest_stat)
    verify_report_payload(LATEST, latest, latest_size, latest_sha256) unless rolled_back
    sync_directory
    remove_journal(bindings, journal_revision, destination)
    rolled_back ? :rolled_back : :committed
  end

  def publish_transaction(history, report, row, destination, isolation, scope, lock_identity)
    raise 'report_history_changed' unless inode(history.stat) == inode(checked_stat(HISTORY))

    recover(history, lock_identity, destination)
    history_stat = history.stat
    baseline_revision = file_revision(history_stat)
    offset = history_stat.size
    baseline_stat = checked_stat(LATEST)
    old_latest = inode(baseline_stat)
    baseline = verify_alignment(history, offset, latest_stat: baseline_stat)
    assert_file_revision(HISTORY, baseline_revision, 'report_history_changed')
    if baseline
      committed_at = scan_started_at(baseline.fetch('at'))
      raise 'future_committed_report_timestamp' if committed_at > Time.now
      raise 'stale_report' if scan_started_at(report.fetch('at')) < committed_at
    end

    remove_if_present(LATEST_STAGE, lock_identity)
    remove_if_present(JOURNAL_STAGE, lock_identity)
    if baseline && !baseline.key?(HISTORY_END_OFFSET)
      # Adopt a legacy pair under the lock before creating any new journal.
      # A crash here leaves the same report and unchanged history on either side of the rename.
      assert_lock(lock_identity)
      history.fsync
      baseline[HISTORY_END_OFFSET] = offset.to_s
      adopted_bytes = JSON.pretty_generate(baseline) + "\n"
      adopted = durable_stage(LATEST_STAGE, adopted_bytes, lock_identity)
      assert_destination(*destination)
      assert_file_revision(HISTORY, baseline_revision, 'report_history_changed')

      bindings = { HISTORY => inode(history.stat), LATEST => old_latest, LATEST_STAGE => adopted,
                   LOCK => lock_identity }
      assert_file_identities(bindings, 'report_files_changed')
      _, stage_revision = verify_report_payload(LATEST_STAGE, adopted, adopted_bytes.bytesize,
                                                Digest::SHA256.hexdigest(adopted_bytes))
      promote_staged_report(stage_revision, baseline_revision, bindings, destination, scope)
      old_latest = adopted
    end
    end_offset = offset + row.bytesize
    report[HISTORY_END_OFFSET] = end_offset.to_s
    latest_bytes = JSON.pretty_generate(report) + "\n"
    new_latest = durable_stage(LATEST_STAGE, latest_bytes, lock_identity)
    record = { version: 2, offset: offset, prefix_sha256: history_prefix_sha256(history, offset),
               row: row, history: inode(history.stat),
               old_latest: old_latest, new_latest: new_latest,
               latest_size: latest_bytes.bytesize, latest_sha256: Digest::SHA256.hexdigest(latest_bytes) }
    assert_file_revision(HISTORY, baseline_revision, 'report_history_changed')

    journal_payload = JSON.generate(record)
    journal = durable_stage(JOURNAL_STAGE, journal_payload, lock_identity, limit: MAX_BYTES + JOURNAL_INTEGRITY_BYTES)
    report_bindings = { HISTORY => record[:history], LATEST => old_latest, LATEST_STAGE => new_latest }
    assert_isolated(isolation, opened: [history])
    sync_directory
    assert_file_identities(report_bindings.merge(JOURNAL_STAGE => journal, JOURNAL => nil, LOCK => lock_identity))
    journal_stage_revision = verify_journal_payload(JOURNAL_STAGE, journal, journal_payload)
    assert_file_revision(HISTORY, baseline_revision, 'report_history_changed')
    assert_file_revision(JOURNAL_STAGE, journal_stage_revision, 'report_transaction_unverified')
    assert_destination(*destination)

    rename_durably(JOURNAL_STAGE, JOURNAL)
    transaction_bindings = report_bindings.merge(JOURNAL => journal, LOCK => lock_identity)
    assert_file_identities(transaction_bindings)
    assert_file_revision(HISTORY, baseline_revision, 'report_history_changed')
    journal_revision = verify_journal_payload(JOURNAL, journal, journal_payload)

    begin
      assert_scope_snapshot(scope)
      assert_file_revision(HISTORY, baseline_revision, 'report_history_changed')
      assert_file_revision(JOURNAL, journal_revision, 'report_transaction_unverified')
      assert_destination(*destination)
      raise 'report_write_incomplete' unless history.write(row) == row.bytesize
      history.fsync
      raise 'report_history_changed' unless history.size == end_offset
      assert_destination(*destination)
      assert_isolated(isolation, opened: [history])
      assert_file_identities(transaction_bindings, 'report_files_changed')

      history_revision = file_revision(history.stat)
      unless recovery_tail(history, offset, row, record[:prefix_sha256]) == row.b &&
             file_revision(history.stat) == history_revision
        raise 'report_history_changed'
      end
      _, stage_revision = verify_report_payload(LATEST_STAGE, new_latest, record[:latest_size],
                                                record[:latest_sha256])
      promote_staged_report(stage_revision, history_revision, transaction_bindings, destination, scope,
                            journal_revision: journal_revision)
    rescue StandardError
      recovery = recover(history, lock_identity, destination,
                         expected_journal: journal, expected_payload: journal_payload)
      return end_offset if recovery == :committed

      raise
    end
    remove_journal({ HISTORY => record[:history], LATEST => new_latest, LATEST_STAGE => nil,
                     JOURNAL => journal, LOCK => lock_identity }, journal_revision, destination)
    end_offset
  end

  def publish(report, path, expected, isolation: nil, scope: nil)
    row = bounded(JSON.generate(report_history_row(report)) + "\n")
    raise 'future_report_timestamp' if scan_started_at(report.fetch('at')) > Time.now

    # Transaction filenames can disappear while another publisher owns the lock.
    assert_destination(path, expected)
    checked_stat(LOCK)
    File.open(LOCK, File::RDWR | File::CREAT | OPEN_SAFE, 0o600) do |lock|
      lock_identity = inode(lock.stat)
      assert_lock(lock_identity)
      assert_isolated(isolation, files: [LOCK], opened: [lock])
      assert_safe_acl([File.join(path, LOCK)])

      deadline = Process.clock_gettime(Process::CLOCK_MONOTONIC) + 5
      until lock.flock(File::LOCK_EX | File::LOCK_NB)
        raise 'report_publication_busy' if Process.clock_gettime(Process::CLOCK_MONOTONIC) >= deadline

        sleep(0.025)
      end
      assert_destination(path, expected)
      assert_lock(lock_identity)
      assert_scope_snapshot(scope)
      assert_report_files_acl
      assert_isolated(isolation, opened: [lock])
      raise 'future_report_timestamp' if scan_started_at(report.fetch('at')) > Time.now

      history_flags = File::RDWR | File::APPEND | OPEN_SAFE
      unless checked_stat(HISTORY)
        assert_file_identities({ LATEST => nil, JOURNAL => nil }, 'report_history_missing')
        history_flags |= File::CREAT | File::EXCL
      end
      assert_lock(lock_identity)
      File.open(HISTORY, history_flags, 0o600) do |history|
        history.binmode
        # Recovery must not flush an append to a descriptor it can no longer verify.
        history.sync = true
        assert_isolated(isolation, opened: [lock, history])
        offset = publish_transaction(history, report, row, [path, expected], isolation, scope, lock_identity)
        assert_destination(path, expected)
        offset
      end
    end
  end
end

begin
  mode = ARGV.shift || 'workflow'
  if mode == 'check-acl'
    ReportPublication.assert_safe_acl(ARGV)
  elsif mode == 'publish'
    body = ReportPublication.bounded($stdin.read(ReportPublication::MAX_BYTES + 1) || '')

    raise 'invalid_report_arguments' unless [3, 6].include?(ARGV.length)

    path, device, ino, scheduled, scope_path, scope_payload = ARGV
    if scheduled
      snapshot = JSON.parse(scope_payload)
      revision = snapshot.fetch('revision')
      digest = snapshot.fetch('digest')
      unless revision.is_a?(Array) && revision.length == 5 &&
             revision.all? { |field| field.is_a?(String) && field.match?(/\A-?\d+\z/) } &&
             digest.is_a?(String) && digest.match?(/\A[0-9a-f]{64}\z/)
        raise 'invalid_report_arguments'
      end
      scope = { path: scope_path, revision: revision, digest: digest }
      isolation = [revision.first(2).map { |field| Integer(field, 10) }, scheduled]
    end
    puts ReportPublication.publish(JSON.parse(body), path, [Integer(device), Integer(ino)],
                                   isolation: isolation, scope: scope)
  else
    body = $stdin.read(1_000_001)
    raise 'workflow_too_large' if body.bytesize > 1_000_000

    puts JSON.generate(probe(body))
  end
rescue StandardError => error
  if %w[publish check-acl].include?(mode)
    category = error.message.match?(/\A[a-z_]+\z/) ? error.message : 'report_publication_failed'
    warn category
  else
    puts JSON.generate(error: 'workflow_unparseable')
  end
  exit 1
end
