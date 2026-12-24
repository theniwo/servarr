# Bazarr subtitle queue

This Compose service requests subtitles through Bazarr for TV series only. It searches at most 10 episodes per day, rotates across series, and accepts at most 10 downloads per daily batch. Each request must have a Bazarr score of at least 70. Missing or unindexed matches are retried after 14 days.

Every series gets normal German and English subtitles. Forced German and English subtitles are also requested except for The Office (US) and series where every indexed episode has English audio only. Movie subtitle requests are left to the existing manual workflow.

Run `configure_bazarr.py` once inside the Bazarr container before starting the queue. It creates a normal DE/EN profile, saves a consistent database backup, and moves Bazarrs built-in bulk searches and upgrade scans to a 100-year interval. The queue assigns the correct profiles to series and keeps its retry state in a Compose named volume.
