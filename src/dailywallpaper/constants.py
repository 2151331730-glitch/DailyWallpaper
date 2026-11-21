# src/dailywallpaper/constants.py
"""Numbers that must agree across modules.

BANNED_MAX_RATING used to be written by hand in four modules and drifted;
the same for the sound key. One place now, imported everywhere.
"""

# A rating this low means "never show me this again".
BANNED_MAX_RATING = 2
# A rating this high means "I like this one" (kept on disk, may come back).
# Ratings are 1-10 since schema v2; the two places that asked for ">= 4" were
# written for the old five-point scale, where 4-5 was the top. On ten points
# 4 is below this user's own average (4.55 over 399 ratings), so a picture
# rated 4/10 was protected as a favourite and offered back as "以前用过、评价
# 不错的一张". 7-10 is the same top 40% of the scale that 4-5 was.
LIKED_MIN_RATING = 7
# The tray sound switch, stored in the state table.
SOUND_KEY = "sound_enabled"
# WE forgets its mute state on restart; the guard re-asserts it this often.
SOUND_REASSERT_SECONDS = 60.0
# Only the head of the ranked list is downloaded up front. Three was enough on
# a day the image host stayed up; on a day it did not, the whole shortlist
# beyond those three had no file, every click went to the host again, and the
# day fell back to whatever happened to be on disk (11-09..11-15: 1-9 of 25-30
# kept, and the desktop ran on Bing). Twelve keeps a few days of clicks
# answerable offline for ~40 MB (full images average 3.2 MB here), and only
# the daily network pass pays it -- a click never waits on these.
MATERIALIZE_TOP_N = 12
# Stop a prepare pass after this many rate-limit refusals in a row.
RATE_LIMIT_ABORT_AFTER = 6
# At most this many search intents are honoured per prepare; each one costs a
# request per source, and the newest matter most.
MAX_SEARCH_INTENTS = 3
# A rough per-call estimate handed to the budget guard before paid work.
ESTIMATE_CNY = 0.003
# Video files that can be used directly from disk.
VIDEO_SUFFIXES = {".mp4", ".webm", ".mov", ".avi", ".mkv"}
# What Windows itself accepts as a desktop background, plus the two formats
# Wallhaven serves. Used to tell "the user set a picture" from "Wallpaper
# Engine put its live wallpaper back".
IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif"}
# Sponsor page (爱发电). Empty hides the tray entry and the README line.
DONATE_URL = "https://afdian.com/a/guoxinha"
