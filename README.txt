Anysex Home + Indian Scraper

Root: / and /videos/new/ to /videos/new/5/ => category home
Indian category pages: 1,2,3,4,5,6,7,8,10,11,13,14 => category indian

Edit only anysex_config.json:
  categories[].urls : explicit page URLs (for home/new or custom listings)
  categories[].slug : saved category name
  categories[].pages : numeric pages for /videos/categories/{slug}/{page}/
  max_videos_per_page: 0 means no per-listing cap. Beware many pages can take longer than GitHub's timeout.

The first category wins for duplicate video page URLs. Home is configured first.
Use only with authorized access. Signed MP4 URLs may expire.

Run: python anysex_scraper.py --config anysex_config.json
Output: anysex_playlist.json
