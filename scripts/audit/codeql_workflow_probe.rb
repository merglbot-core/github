# frozen_string_literal: true

# Project only executable workflow structure; never execute the YAML.
require 'json'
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

module ReportAcl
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
end

begin
  mode = ARGV.shift || 'workflow'
  if mode == 'check-acl'
    ReportAcl.assert_safe_acl(ARGV)
  else
    body = $stdin.read(1_000_001)
    raise 'workflow_too_large' if body.bytesize > 1_000_000

    puts JSON.generate(probe(body))
  end
rescue StandardError => error
  if mode == 'check-acl'
    category = error.message.match?(/\A[a-z_]+\z/) ? error.message : 'report_acl_unverified'
    warn category
  else
    puts JSON.generate(error: 'workflow_unparseable')
  end
  exit 1
end
