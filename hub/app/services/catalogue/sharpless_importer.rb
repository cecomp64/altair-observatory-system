module Catalogue
  # Sharpless HII regions, Sh2 (VizieR VII/20).
  class SharplessImporter < Importer
    QUERY = 'SELECT Sh2, "_RA.icrs" AS ra_icrs, "_DE.icrs" AS dec_icrs, Diam FROM "VII/20/catalog"'.freeze
    ASU = { source: "VII/20/catalog", columns: "Sh2,Diam" }.freeze

    private

    def source = "sharpless"

    def each_record(content)
      vizier_rows(content).each do |row|
        number = row["sh2"].to_s.strip.sub(/\ASh2[-\s]*/i, "")
        ra = float(row["ra_icrs"])
        dec = float(row["dec_icrs"])
        next skip! if number.blank? || ra.nil? || dec.nil?

        yield({
          primary_name: "Sh2-#{number}",
          aliases: [ [ "Sh2-#{number}", "Sharpless" ], [ "Sharpless #{number}", "Sharpless" ] ],
          attributes: { ra_deg: ra.round(5), dec_deg: dec.round(5), object_type: "HII Region",
                        size_major_arcmin: float(row["diam"]), source_ref: "Sh2-#{number}" }
        })
      end
    end
  end
end
