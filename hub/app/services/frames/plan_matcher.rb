module Frames
  # Frame -> exposure plan (§4.3): same target, same canonical filter, and
  # exposure within 0.5 s. Only lights count toward plans.
  module PlanMatcher
    module_function

    def match(frame)
      return nil unless frame.light? && frame.target && frame.filter && frame.exposure_s

      # A plan that still wants frames wins over one retired when its filter or
      # exposure was replaced, so switching back doesn't feed the old record.
      matches = frame.target.exposure_plans.select { |plan| plan.matches?(frame.filter, frame.exposure_s) }
      matches.find { |plan| !plan.retired? } || matches.first
    end
  end
end
