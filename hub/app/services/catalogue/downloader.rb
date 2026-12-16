module Catalogue
  # Fetches catalogue sources: OpenNGC from GitHub, LDN/LBN/Sharpless from VizieR.
  module Downloader
    VIZIER_TAP_URL = "https://tapvizier.cds.unistra.fr/TAPVizieR/tap/sync".freeze
    ASU_URL = "https://vizier.cfa.harvard.edu/viz-bin/asu-tsv".freeze
    VizierError = Class.new(StandardError)
    IMPORTERS = { "openngc" => OpenNgcImporter, "ldn" => LdnImporter, "lbn" => LbnImporter,
                  "sharpless" => SharplessImporter }.freeze

    module_function

    def fetch(catalogue)
      case catalogue
      when "openngc" then get(OpenNgcImporter::URL)
      when "ldn" then vizier(LdnImporter)
      when "lbn" then vizier(LbnImporter)
      when "sharpless" then vizier(SharplessImporter)
      else raise ArgumentError, "unknown catalogue #{catalogue.inspect}"
      end
    end

    def get(url)
      response = connection.get(url)
      raise "GET #{url} failed: HTTP #{response.status}" unless response.success?

      response.body.force_encoding("UTF-8")
    end

    # CDS's TAP server first; when it can't be reached (it goes down now and
    # then), the Harvard VizieR mirror's ASU interface, converted to the same CSV.
    def vizier(importer)
      tap(importer::QUERY)
    rescue Faraday::Error, VizierError => e
      Rails.logger.warn("[catalogue] VizieR TAP failed (#{e.message}); trying the #{ASU_URL} mirror")
      asu(**importer::ASU)
    end

    def asu(source:, columns:)
      response = connection.get(ASU_URL, { "-source" => source, "-out.max" => "unlimited", "-out.add" => "_RAJ,_DEJ", "-out" => columns })
      raise VizierError, "VizieR mirror query failed: HTTP #{response.status}" unless response.success?

      tsv_to_csv(response.body.force_encoding("UTF-8"))
    end

    # ASU TSV: "#" comments, a header row, then a units row and a dashes row.
    # Positions become ra_icrs / dec_icrs, as in the TAP queries (J2000 and ICRS
    # differ by milliarcseconds).
    def tsv_to_csv(tsv)
      rows = tsv.lines.reject { |l| l.start_with?("#") || l.strip.empty? }.map { |l| l.chomp.split("\t", -1).map(&:strip) }
      raise VizierError, "VizieR mirror returned no table" if rows.size < 3

      header = rows.first.map { |h| { "_RAJ2000" => "ra_icrs", "_DEJ2000" => "dec_icrs" }.fetch(h, h) }
      CSV.generate { |csv| ([ header ] + rows.drop(3)).each { |row| csv << row } }
    end

    def tap(query)
      response = connection.post(VIZIER_TAP_URL, { REQUEST: "doQuery", LANG: "ADQL", FORMAT: "csv", QUERY: query })
      raise VizierError, "VizieR query failed: HTTP #{response.status}" unless response.success?

      response.body.force_encoding("UTF-8")
    end

    def connection
      Faraday.new(request: { timeout: 180, open_timeout: 15 }) do |f|
        f.request :url_encoded
        f.response :follow_redirects if defined?(Faraday::FollowRedirects)
      end
    end
  end
end
