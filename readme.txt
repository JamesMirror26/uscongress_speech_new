Unified Congressional Record Scraper

Files
- congress_record_scraper.py: unified entrypoint for GovInfo scraping and parsing
- speaker_scraper.py: regex-based speech parser used after HTML text is downloaded


API keys
Pass one or more GovInfo API keys with --api-keys as a comma-separated string.
Example format:
--api-keys "YOUR_KEY_1,YOUR_KEY_2"

Important note about CREC
The current CREC branch inside congress_record_scraper.py still delegates to the original CREC_scraper.main implementation.
If you want CREC mode to run from this repo as-is, place the original CREC_scraper.py in the same folder, or refactor the CREC logic directly into congress_record_scraper.py.
The CRECB workflow in this repo runs directly from the files present here.

How to run

1. CRECB (recommended modern workflow, 2011+)
This workflow fetches granule-level HTML and MODS metadata from GovInfo, skips issue-level duplicates, parses speeches, and writes a day-level CSV.

Example:
python congress_record_scraper.py CRECB output --start-year 2017 --end-year 2017 --api-keys "YOUR_KEY_1,YOUR_KEY_2" --workers 8 --parallel

Arguments:
- output: top-level output directory
- --start-year: first CRECB year to scrape; must be 2011 or later
- --end-year: last CRECB year to scrape
- --api-keys: comma-separated GovInfo keys
- --workers: parallel worker threads
- --parallel / --no-parallel: enable or disable parallel fetch
- --per-key-hourly-limit: optional per-key throttle

2. CREC (original daily workflow)
This workflow still uses the original CREC logic and is intended to fetch daily CREC granules, parse speeches, and write a day-level CSV.

Example:
python congress_record_scraper.py CREC output --years 2 --api-keys "YOUR_KEY_1,YOUR_KEY_2" --workers 8 --parallel
python congress_record_scraper.py CRECB output --start-year 2017 --end-year 2017 --api-keys "KEY1,KEY2" --workers 8 --parallel

Arguments:
- output: top-level output directory
- --years: number of years to go back, counting backward from yesterday
- --year-start: optional year to use for the end date's year
- --api-keys: comma-separated GovInfo keys
- --workers: parallel worker threads
- --parallel / --no-parallel: enable or disable parallel fetch
- --per-key-hourly-limit: optional per-key throttle

Expected output structure
Both workflows write day-level folders with the same general layout:

output/
  YYYY/
    MM/
      DD/
        raw_html_YYYY-MM-DD/
          1-<granule_id>.html
          2-<granule_id>.html
          ...
        raw_xml_YYYY-MM-DD/
          1-<granule_id>.xml
          2-<granule_id>.xml
          ...
        parsed_speeches_YYYY-MM-DD.csv

What each output contains
- raw_html_YYYY-MM-DD: one HTML file per downloaded granule, indexed in deterministic order
- raw_xml_YYYY-MM-DD: the matching MODS metadata files for those granules
- parsed_speeches_YYYY-MM-DD.csv: speech-level parsed output produced after running speaker_scraper.py over the combined text

CSV variables
The parsed speech CSV contains these columns:
- date: speech date in YYYY-MM-DD format
- granule_id: GovInfo granule id for the source document
- title: granule title from MODS or summary metadata
- speaker: parsed speaker label from the transcript
- text: parsed speech text
- bioGuideId: speaker Bioguide identifier if available in MODS
- full_name: normalized speaker full name if available in MODS
- party: speaker party if available in MODS
- state: speaker state if available in MODS
- gender: inferred from titles such as Mr./Ms./Mrs. when possible
- chamber: chamber inferred from the text stream, H or S when available
- speaker_chamber: chamber recorded in MODS for the matched speaking member when available

Interpretation notes
- Not every parsed speech will have person-level metadata. Institutional speakers such as The PRESIDING OFFICER or cases without matching MODS member records will have blank metadata fields.
- The CRECB workflow here is designed for modern bound-edition data with HTML/MODS availability, not for older PDF-only years.
