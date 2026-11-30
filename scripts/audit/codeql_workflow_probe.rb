# frozen_string_literal: true

# Project only executable workflow structure; never execute the YAML.
require 'date'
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

# Shared with the scanner so an installation still needs only its existing two files.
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

    scope_path, scope_identity, scheduled = isolation
    scope = referenced_stat(scope_path)
    raise 'invalid_installation_scope' unless scope&.file? && inode(scope) == scope_identity
    raise 'output_must_be_isolated' if inode(File.stat('.')) == inode(referenced_stat(scheduled))

    assert_files_disjoint(scope_identity, scheduled, files, opened)
  end

  def referenced_stat(path)
    File.stat(path)
  rescue Errno::ENOENT
    nil
  end

  def assert_files_disjoint(scope_identity, scheduled, files, opened)
    scheduled_identities = REPORT_FILES.map do |name|
      begin
        stat = File.lstat(File.join(scheduled, name))
        raise 'output_must_be_isolated' if stat.symlink?

        inode(stat)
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

  def assert_directory(path, expected, include_files: true)
    [File.lstat('.'), File.lstat(path)].each do |stat|
      unless stat.directory? && inode(stat) == expected && stat.uid == Process.euid && (stat.mode & 0o022).zero?
        raise 'report_directory_changed'
      end
    end
    paths = [path]
    ancestor = File.dirname(path)
    loop do
      stat = File.lstat(ancestor)
      unless stat.directory? && [0, Process.euid].include?(stat.uid) &&
             ((stat.mode & 0o022).zero? || (stat.mode & 0o1000).positive?)
        raise 'unsafe_report_ancestor'
      end
      paths << ancestor
      parent = File.dirname(ancestor)
      break if parent == ancestor

      ancestor = parent
    end
    if include_files
      REPORT_FILES.each do |file|
        paths << File.join(path, file) if checked_stat(file)
      end
    end
    assert_safe_acl(paths)
  end

  def sync_directory
    File.open('.', File::RDONLY, &:fsync)
  end

  def bounded(bytes)
    raise 'report_too_large' if bytes.bytesize > MAX_BYTES

    bytes
  end

  def read_report_file(path, expected)
    File.open(path, File::RDONLY | OPEN_SAFE) do |file|
      raise 'report_files_changed' unless inode(file.stat) == inode(expected)

      bounded(file.read(MAX_BYTES + 1) || '')
    end
  end

  def durable_stage(path, bytes)
    bounded(bytes)
    File.open(path, File::WRONLY | File::CREAT | File::EXCL | OPEN_SAFE, 0o600) do |file|
      raise 'report_write_incomplete' unless file.write(bytes) == bytes.bytesize
      file.flush
      file.fsync
      inode(file.stat)
    end
  end

  def remove_if_present(path)
    File.unlink(path) if checked_stat(path)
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
    raise 'invalid_history_tail' if start.positive? && separator.nil?

    row = JSON.parse(bounded(tail.byteslice((separator || -1) + 1..row_end)))
    raise 'invalid_history_tail' unless row.is_a?(Hash) && row['at'].is_a?(String) && !row['at'].empty?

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

  def verify_alignment(history, end_offset = history.size, require_offset: false)
    tail = verify_tail(history, end_offset)
    latest_stat = checked_stat(LATEST)
    latest = latest_stat && JSON.parse(read_report_file(LATEST, latest_stat))
    raise 'report_history_mismatch' if latest_stat && !latest.is_a?(Hash)

    expected = latest && report_history_row(latest)
    raise 'report_history_mismatch' unless tail == expected
    if latest && (require_offset || latest.key?(HISTORY_END_OFFSET))
      raise 'report_history_mismatch' unless latest[HISTORY_END_OFFSET] == end_offset.to_s
    end

    latest
  rescue JSON::ParserError, KeyError, TypeError, NoMethodError
    raise 'report_history_mismatch'
  end

  def history_prefix_sha256(history, length)
    require 'digest'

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

  def verify_staged_report(record, end_offset, row, require_offset:)
    staged_stat = checked_stat(LATEST_STAGE)
    unless staged_stat && inode(staged_stat) == record.fetch('new_latest')
      raise 'report_transaction_unverified'
    end

    staged = JSON.parse(read_report_file(LATEST_STAGE, staged_stat))
    raise 'report_transaction_unverified' unless staged.is_a?(Hash)

    offset_valid = staged[HISTORY_END_OFFSET] == end_offset.to_s ||
                   (!require_offset && !staged.key?(HISTORY_END_OFFSET))
    unless offset_valid &&
           (JSON.generate(report_history_row(staged)) + "\n").b == row
      raise 'report_transaction_unverified'
    end
  rescue JSON::ParserError, KeyError, TypeError, NoMethodError
    raise 'report_transaction_unverified'
  end

  def assert_recovery_binding(history, journal)
    unless inode(history.stat) == inode(checked_stat(HISTORY)) && inode(journal) == inode(checked_stat(JOURNAL))
      raise 'report_transaction_unverified'
    end
  end

  def recover(history)
    journal_stat = checked_stat(JOURNAL)
    return unless journal_stat

    assert_recovery_binding(history, journal_stat)
    record = JSON.parse(read_report_file(JOURNAL, journal_stat))
    version = record.fetch('version')
    offset = record.fetch('offset')
    row = record.fetch('row').b
    raise 'invalid_report_journal' unless version.is_a?(Integer) && [1, 2].include?(version) &&
                                          offset.is_a?(Integer) && offset >= 0 &&
                                          row.end_with?("\n") && inode(history.stat) == record.fetch('history')

    size = history.size
    raise 'report_history_changed' unless size.between?(offset, offset + row.bytesize)

    if version == 2
      prefix = record.fetch('prefix_sha256')
      raise 'report_history_changed' unless prefix == history_prefix_sha256(history, offset)
    end

    latest = inode(checked_stat(LATEST))
    history.seek(offset)
    appended = history.read(size - offset)
    if latest == record.fetch('old_latest')
      # A legacy latest without an offset can corroborate an intact history
      # tail. Truncation always requires a recorded boundary.
      require_offset = version == 2 || size > offset
      verify_alignment(history, offset, require_offset: require_offset)
      # A missing stage may be discarded when the committed history is intact
      # and no bytes need to be removed.
      if size > offset || checked_stat(LATEST_STAGE)
        verify_staged_report(record, offset + row.bytesize, row, require_offset: require_offset)
      end
      raise 'report_history_changed' if version == 1 && !row.start_with?(appended)

      if size > offset
        assert_recovery_binding(history, journal_stat)
        history.truncate(offset)
      end
    elsif latest != record.fetch('new_latest') || appended != row
      raise 'report_transaction_unverified'
    end
    history.flush
    # A prior recovery may have truncated successfully but failed its fsync.
    history.fsync
    verify_alignment(history, require_offset: version == 2)
    sync_directory
    assert_recovery_binding(history, journal_stat)
    File.unlink(JOURNAL)
    sync_directory
  end

  def publish_transaction(history, report, row, path, expected, isolation)
    raise 'report_history_changed' unless inode(history.stat) == inode(checked_stat(HISTORY))

    recover(history)
    old_latest = inode(checked_stat(LATEST))
    baseline = verify_alignment(history)
    if baseline
      committed_at = scan_started_at(baseline.fetch('at'))
      raise 'future_committed_report_timestamp' if committed_at > Time.now
      raise 'stale_report' if scan_started_at(report.fetch('at')) < committed_at
    end

    remove_if_present(LATEST_STAGE)
    remove_if_present(JOURNAL_STAGE)
    offset = history.size
    if baseline && !baseline.key?(HISTORY_END_OFFSET)
      # Adopt a legacy pair under the lock before creating any new journal.
      # A crash here leaves the same report and unchanged history on either side of the rename.
      baseline[HISTORY_END_OFFSET] = offset.to_s
      adopted = durable_stage(LATEST_STAGE, JSON.pretty_generate(baseline) + "\n")
      assert_directory(path, expected)
      assert_isolated(isolation, opened: [history])
      unless inode(checked_stat(HISTORY)) == inode(history.stat) && inode(checked_stat(LATEST)) == old_latest &&
             inode(checked_stat(LATEST_STAGE)) == adopted
        raise 'report_files_changed'
      end

      File.rename(LATEST_STAGE, LATEST)
      sync_directory
      old_latest = adopted
    end
    end_offset = offset + row.bytesize
    report[HISTORY_END_OFFSET] = end_offset.to_s
    new_latest = durable_stage(LATEST_STAGE, JSON.pretty_generate(report) + "\n")
    record = { version: 2, offset: offset, prefix_sha256: history_prefix_sha256(history, offset),
               row: row, history: inode(history.stat),
               old_latest: old_latest, new_latest: new_latest }
    durable_stage(JOURNAL_STAGE, JSON.generate(record))
    assert_isolated(isolation, opened: [history])
    sync_directory
    File.rename(JOURNAL_STAGE, JOURNAL)
    sync_directory
    begin
      raise 'report_write_incomplete' unless history.write(row) == row.bytesize
      history.flush
      history.fsync
      raise 'report_history_changed' unless history.size == end_offset
      assert_directory(path, expected)
      assert_isolated(isolation, opened: [history])
      unless inode(checked_stat(HISTORY)) == record[:history] && inode(checked_stat(LATEST)) == old_latest &&
             inode(checked_stat(LATEST_STAGE)) == new_latest
        raise 'report_files_changed'
      end

      File.rename(LATEST_STAGE, LATEST)
      sync_directory
    rescue StandardError
      recover(history)
      raise
    end
    File.unlink(JOURNAL)
    sync_directory
    end_offset
  end

  def publish(report, path, expected, isolation: nil)
    row = bounded(JSON.generate(report_history_row(report)) + "\n")
    raise 'future_report_timestamp' if scan_started_at(report.fetch('at')) > Time.now

    # Transaction filenames can disappear while another publisher owns the lock.
    assert_directory(path, expected, include_files: false)
    assert_isolated(isolation, files: [LOCK])
    checked_stat(LOCK)
    File.open(LOCK, File::RDWR | File::CREAT | OPEN_SAFE, 0o600) do |lock|
      raise 'report_lock_changed' unless inode(lock.stat) == inode(checked_stat(LOCK))
      assert_isolated(isolation, files: [LOCK], opened: [lock])
      assert_safe_acl([File.join(path, LOCK)])

      deadline = Process.clock_gettime(Process::CLOCK_MONOTONIC) + 5
      until lock.flock(File::LOCK_EX | File::LOCK_NB)
        raise 'report_publication_busy' if Process.clock_gettime(Process::CLOCK_MONOTONIC) >= deadline

        sleep(0.025)
      end
      assert_directory(path, expected)
      raise 'report_lock_changed' unless inode(lock.stat) == inode(checked_stat(LOCK))
      assert_isolated(isolation, opened: [lock])
      raise 'future_report_timestamp' if scan_started_at(report.fetch('at')) > Time.now

      checked_stat(HISTORY)
      File.open(HISTORY, File::RDWR | File::APPEND | File::CREAT | OPEN_SAFE, 0o600) do |history|
        history.binmode
        # Recovery must not flush an append to a descriptor it can no longer verify.
        history.sync = true
        assert_isolated(isolation, opened: [lock, history])
        publish_transaction(history, report, row, path, expected, isolation)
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

    raise 'invalid_report_arguments' unless [3, 7].include?(ARGV.length)

    path, device, ino, scope_path, scope_device, scope_ino, scheduled = ARGV
    isolation = [scope_path, [Integer(scope_device), Integer(scope_ino)], scheduled] if scope_path
    puts ReportPublication.publish(JSON.parse(body), path, [Integer(device), Integer(ino)], isolation: isolation)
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
