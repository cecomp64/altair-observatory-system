require "rails_helper"

RSpec.describe "Pausing, resuming and adding to targets", type: :request do
  let(:owner) { create(:user) }
  let(:telescope) { create(:telescope) }
  let!(:train) { create(:optical_train, telescope: telescope, key: "esprit", filters: [ { "name" => "Ha" }, { "name" => "OIII" } ]) }
  let(:project) { create(:project, user: owner) }
  let(:target) { create(:target, user: owner, project: project, telescope: telescope, optical_train: train, status: :active) }
  let!(:plan) { create(:exposure_plan, target: target, filter: "Ha", desired_count: 10, completed_count: 4) }

  def active_target_ids
    @key ||= create(:api_key, telescope: telescope)
    get "/api/v1/telescopes/#{telescope.slug}/active_targets", headers: { "Authorization" => "Bearer #{@key.plaintext_token}" }
    response.parsed_body["targets"].map { |t| t["id"] }
  end

  before { sign_in owner }

  def make_frame(**attrs)
    @n = (@n || 0) + 1
    Frame.create!({ sha256: Digest::SHA256.hexdigest("f#{@n}"), telescope: telescope, optical_train: train, target: target, project: project,
                    image_type: "light", filter: "Ha", exposure_s: 300, night: Date.current, date_obs: Time.current,
                    file_name: "f#{@n}.fits", logical_path: "L/f#{@n}.fits" }.merge(attrs))
  end

  it "pauses a target off the telescope's list and resumes it" do
    expect(active_target_ids).to eq([ target.id ])

    post pause_target_path(target)
    expect(response).to redirect_to(target_path(target))
    expect(target.reload).to be_paused
    expect(active_target_ids).to be_empty

    get target_path(target)
    expect(response.body).to include("Paused", "Resume")

    post resume_target_path(target)
    expect(target.reload).not_to be_paused
    expect(active_target_ids).to eq([ target.id ])
  end

  it "pauses and resumes a whole project" do
    post pause_project_path(project)
    expect(project.reload).to be_paused
    expect(active_target_ids).to be_empty
    get project_path(project)
    expect(response.body).to include("Resume project", "Project paused")

    post resume_project_path(project)
    expect(project.reload).to be_active
    expect(active_target_ids).to eq([ target.id ])
  end

  it "doesn't let another member pause someone else's target" do
    sign_in create(:user)
    post pause_target_path(target)
    expect(target.reload).not_to be_paused
  end

  describe "exposure plans" do
    it "raises a count, adds a filter and removes an untouched plan" do
      untouched = create(:exposure_plan, target: target, filter: "OIII", exposure_seconds: 600, desired_count: 5)
      get edit_target_plans_path(target)
      expect(response.body).to include("Add a plan")

      patch target_plans_path(target), params: { target: {
        plans: { plan.id.to_s => { desired_count: "30" }, untouched.id.to_s => { desired_count: "5", remove: "1" } },
        new_plan: { filter: "oiii", exposure_seconds: "300", desired_count: "12" }
      } }

      expect(response).to redirect_to(target_path(target))
      plans = target.exposure_plans.reload.order(:id)
      expect(plans.map(&:to_s)).to eq([ "Ha 300s x30", "OIII 300s x12" ])
      expect(ExposurePlan.exists?(untouched.id)).to be(false)
      expect(target.target_events.last.payload).to include("status" => "plans_updated")
    end

    it "won't remove a plan with captured frames" do
      patch target_plans_path(target), params: { target: { plans: { plan.id.to_s => { desired_count: "10", remove: "1" } } } }
      expect(response).to have_http_status(:unprocessable_content)
      expect(plan.reload).to be_present
    end

    it "rejects a filter the optical train doesn't have, changing nothing" do
      patch target_plans_path(target), params: { target: {
        plans: { plan.id.to_s => { desired_count: "50" } }, new_plan: { filter: "Sii", exposure_seconds: "300", desired_count: "5" }
      } }
      expect(response).to have_http_status(:unprocessable_content)
      expect(plan.reload.desired_count).to eq(10)
    end

    it "edits a plan nothing was captured for in place" do
      fresh = create(:exposure_plan, target: target, filter: "OIII", exposure_seconds: 600, desired_count: 5)
      patch target_plans_path(target), params: { target: { plans: { fresh.id.to_s => { filter: "Ha", exposure_seconds: "900", desired_count: "7" } } } }

      expect(response).to redirect_to(target_path(target))
      expect(fresh.reload.to_s).to eq("Ha 900s x7")
      expect(target.exposure_plans.count).to eq(2)
    end

    describe "changing the filter or exposure of a partly captured plan" do
      let!(:light) do
        make_frame(exposure_plan: plan)
      end

      before do
        patch target_plans_path(target), params: { target: {
          plans: { plan.id.to_s => { filter: "OIII", exposure_seconds: "600", desired_count: "8" } }
        } }
      end

      it "keeps the old row as a record and starts a new one" do
        expect(response).to redirect_to(target_path(target))
        expect(plan.reload).to have_attributes(filter: "Ha", exposure_seconds: 300, completed_count: 4, desired_count: 4)
        expect(plan).to be_retired
        expect(light.reload.exposure_plan).to eq(plan)

        added = target.exposure_plans.where.not(id: plan.id).sole
        expect(added).to have_attributes(filter: "OIII", exposure_seconds: 600, desired_count: 8, completed_count: 0)
      end

      it "only schedules the new row, with progress still counting what was shot" do
        get "/api/v1/telescopes/#{telescope.slug}/active_targets", headers: { "Authorization" => "Bearer #{create(:api_key, telescope: telescope).plaintext_token}" }
        plans = response.parsed_body["targets"].sole["exposure_plans"]
        expect(plans.map { |p| [ p["filter"], p["remaining_count"] ] }).to eq([ [ "Ha", 0 ], [ "OIII", 8 ] ])
        expect(target.reload.total_completed_exposures).to eq(4)
      end

      it "leaves a closed row alone on later saves and matches new frames to the live plan" do
        patch target_plans_path(target), params: { target: { plans: { plan.id.to_s => { filter: "Ha", exposure_seconds: "300", desired_count: "99" } } } }
        expect(plan.reload.desired_count).to eq(4)

        again = create(:exposure_plan, target: target, filter: "Ha", exposure_seconds: 300, desired_count: 6)
        new_frame = make_frame(exposure_plan: nil)
        expect(Frames::PlanMatcher.match(Frame.find(new_frame.id))).to eq(again)
      end
    end

    it "rejects a change that duplicates another plan, changing nothing" do
      create(:exposure_plan, target: target, filter: "OIII", exposure_seconds: 600, desired_count: 5)
      patch target_plans_path(target), params: { target: { plans: { plan.id.to_s => { filter: "OIII", exposure_seconds: "600" } } } }

      expect(response).to have_http_status(:unprocessable_content)
      expect(plan.reload).to have_attributes(filter: "Ha", desired_count: 10)
      expect(target.exposure_plans.count).to eq(2)
    end

    it "reopens a completed target when more frames are asked for" do
      plan.update!(completed_count: 10)
      target.update!(status: :completed)
      get target_path(target)
      expect(response.body).to include("Add frames")

      patch target_plans_path(target), params: { target: { plans: { plan.id.to_s => { desired_count: "20" } } } }
      expect(target.reload).to be_active
      expect(active_target_ids).to eq([ target.id ])
    end
  end

  describe "adding a target to an existing project" do
    let!(:m42) { create(:astro_object, primary_name: "Orion Nebula", ra_deg: 83.82, dec_deg: -5.39) }

    it "runs the wizard in add mode and appends the target" do
      target # the project's first target
      get new_project_path(project_id: project.id)
      expect(response.body).to include("Adding targets to", project.name)

      post project_wizard_add_object_path, params: { astro_object_id: m42.id }
      patch new_project_path, params: { optical_train_id: train.id }
      post project_wizard_add_exposure_plan_path, params: { filter: "Ha", exposure_seconds: 300, desired_count: 20 }
      patch project_wizard_exposures_path
      get project_wizard_review_path
      expect(response.body).to include("Add to #{project.name}")

      expect { post project_wizard_create_path }.to change(Target, :count).by(1).and change(Project, :count).by(0)
      expect(response).to redirect_to(project_path(project))
      added = project.targets.order(:id).last
      expect(added).to have_attributes(name: "Orion Nebula", is_primary: false, status: "submitted", user: owner)
      expect(added.exposure_plans.map(&:to_s)).to eq([ "Ha 300s x20" ])

      get new_project_path(new: 1)
      expect(response.body).not_to include("Adding targets to")
    end

    it "is refused for someone else's project" do
      sign_in create(:user)
      get new_project_path(project_id: project.id)
      expect(response).to redirect_to(root_path)
    end
  end
end
