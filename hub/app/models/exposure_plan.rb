class ExposurePlan < ApplicationRecord
  # A light counts toward a plan when its exposure is within this of the plan's (§4.3).
  EXPOSURE_MATCH_TOLERANCE_S = 0.5

  belongs_to :target
  has_many :frames, dependent: :nullify

  validates :filter, presence: true
  validates :exposure_seconds, numericality: { greater_than: 0 }
  # A retired plan (see #retire!) may be left wanting 0.
  validates :desired_count, numericality: { greater_than: 0 }, unless: :retired?
  validates :desired_count, numericality: { greater_than_or_equal_to: 0 }, if: :retired?
  validates :completed_count, :collected_count, :usable_count, :integrated_count,
    numericality: { greater_than_or_equal_to: 0 }
  validate :filter_is_canonical_for_optical_train
  validate :no_active_duplicate

  def percent_complete
    return 0 if desired_count.zero?

    ((completed_count.to_f / desired_count) * 100).round(1)
  end

  def remaining_count
    [ desired_count - completed_count, 0 ].max
  end

  # What the worker writes into Target Scheduler as the desired count (§4.3).
  # With basis "integrated", frames Target Scheduler accepted but Altair
  # rejected are imaged again.
  def schedule_count
    return desired_count unless target.project&.completion_integrated?

    desired_count + [ completed_count - usable_count, 0 ].max
  end

  # Only a plan nothing was captured for can go: counted frames stay linked.
  def removable?
    completed_count.zero? && collected_count.zero? && !frames.exists?
  end

  # A plan whose filter or exposure was replaced after frames were captured:
  # it stays as the record of those frames, but wants nothing more.
  def retired?
    retired_at.present?
  end

  # Close the plan at what was captured. The frames stay linked and the counts
  # still add up in the project's progress; the rig stops scheduling it.
  def retire!
    update!(desired_count: completed_count, retired_at: Time.current)
  end

  def matches?(filter_name, seconds)
    filter == filter_name && (exposure_seconds - seconds.to_f).abs <= EXPOSURE_MATCH_TOLERANCE_S
  end

  def total_exposure_seconds
    exposure_seconds * desired_count
  end

  def to_s
    "#{filter} #{exposure_seconds}s x#{desired_count}"
  end

  private

  # Frames are matched to a plan by filter and exposure, so two plans that
  # still want frames can't share them. Closed plans don't count. Only checked
  # when the plan is new or its filter or exposure changes.
  def no_active_duplicate
    return if retired? || filter.blank? || exposure_seconds.blank?
    return unless new_record? || will_save_change_to_filter? || will_save_change_to_exposure_seconds?

    clash = target_id.present? &&
      ExposurePlan.where(target_id: target_id, filter: filter, retired_at: nil).where.not(id: id)
        .where("ABS(exposure_seconds - ?::numeric) <= ?::numeric", exposure_seconds, EXPOSURE_MATCH_TOLERANCE_S).exists?
    errors.add(:base, "#{filter} #{exposure_seconds}s is already planned for this target") if clash
  end

  # Only enforced when the optical train has a filter list, and only when the
  # filter changes, so plans created before filter lists existed stay valid.
  def filter_is_canonical_for_optical_train
    return unless new_record? || will_save_change_to_filter?

    train = target&.effective_optical_train
    return if train.nil? || train.filter_names.empty?

    canonical = train.canonical_filter(filter)
    if canonical
      self.filter = canonical
    else
      errors.add(:filter, "must be one of #{train.filter_names.to_sentence(last_word_connector: ' or ')}")
    end
  end
end
