require "rails_helper"

RSpec.describe Catalogue::Downloader do
  let(:tsv) { Rails.root.join("spec/fixtures/catalogue/sharpless_asu.tsv").read }

  it "falls back to the VizieR mirror when TAP can't be reached, and the importer reads the result" do
    allow(described_class).to receive(:tap).and_raise(Faraday::ConnectionFailed, "Failed to open TCP connection")
    connection = instance_double(Faraday::Connection, get: instance_double(Faraday::Response, success?: true, body: tsv.dup))
    allow(described_class).to receive(:connection).and_return(connection)

    csv = described_class.fetch("sharpless")
    expect(connection).to have_received(:get).with(described_class::ASU_URL, hash_including("-source" => "VII/20/catalog", "-out" => "Sh2,Diam"))

    expect(Catalogue::SharplessImporter.import(csv).to_h).to include("imported" => 2, "skipped" => 0)
    expect(AstroObject.find_by_alias("Sh2-155")).to have_attributes(size_major_arcmin: 50.0)
    expect(AstroObject.find_by_alias("Sh2-155").dec_deg.to_f).to eq(62.6)
  end

  it "raises when the mirror returns no table" do
    expect { described_class.tsv_to_csv("# nothing\n") }.to raise_error(Catalogue::Downloader::VizierError)
  end
end
