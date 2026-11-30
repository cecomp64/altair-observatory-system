class AddRetiredAtToExposurePlans < ActiveRecord::Migration[8.1]
  def change
    add_column :exposure_plans, :retired_at, :datetime
  end
end
