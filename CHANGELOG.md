# Changelog

Notable changes to shakelink are listed here, newest first. The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

## [v1.0] (2026-12-28)

### Added

- Receives Raspberry Shake datacast (UDP) and converts each packet to one miniSEED 3 record with Steim2 compression.
- Measures the sample rate, 50 or 100 Hz, from the packet times.
- Serves records to SeedLink v4 clients, with station and stream selection. Clients can resume by sequence number.
- Keeps recent records in a size-limited SQLite database, removing the oldest first. Sequence numbers are not reused after a power cut or a lost database.
- Drops datacast while the clock is not synchronized to a network time source. `--no-ntp-check` turns this off.
- systemd service that runs as an unprivileged user.
- Runs on Python 3.5 or later with no other dependencies.

### Known limitations

- SeedLink v3, time windows, authentication, TLS and WebSocket are not supported.
- Sample rates other than 50 and 100 Hz are not supported.

[Unreleased]: https://github.com/SubGroove/shakelink/compare/v1.0...HEAD
[v1.0]: https://github.com/SubGroove/shakelink/releases/tag/v1.0
