# Changelog

## Unreleased

Initial release as a Salt Extension. The driver was removed from Salt core
in 3008 (saltstack/salt#65970); Salt 3006 and 3007 still ship it built in.
Ported from `salt/cloud/clouds/linode.py` at v3006.27.

### Removed

- Linode API v3 support (about 1,000 lines), which Linode retired.
  `api_version` now defaults to `v4`, and `api_version: v3` raises a clear
  configuration error instead of failing against a dead API.
- The v3-only `get_plan_id` function and `disk_size` profile option.

### Fixed

- `destroy()` returned `None`, so salt-cloud never removed the destroyed
  minion's key. It now returns a result and fires the `destroying` event
  before deleting (it used to fire `destroyed` first).
- Results beyond the first page (100 items) were silently ignored: name
  lookups, `list_nodes*`, and `avail_images`/`avail_sizes`/`avail_locations`
  now follow pagination.
- A Linode created with `clonefrom` kept the API's default label instead of
  the requested name, so later lookups by name failed.
- HTTP 429 responses were retried forever with no delay by default. Retries
  now honor `Retry-After`, fall back to `ratelimit_sleep` (default 1s), and
  stop after 5 attempts. Network errors raise a Salt error instead of a raw
  traceback.
- `create()` raises a clear error when the chosen `ssh_interface` has no
  address, instead of an `IndexError`.
- `boot` called as an action without extra arguments crashed on `None.get`.
- Error messages for wrong call types named the wrong function
  (`avail_sizes`, `reboot`, `show_pricing`).

- An unreadable `ssh_key_files` entry was reported as "Invalid SSH key
  file". It now says the file cannot be read and why, and notes that
  salt-cloud may run as the master's `user` (found live: a key under /root
  with `user: salt`).

### Added

- `userdata_file` and `userdata` profile options pass user data (usually a
  cloud-init `#cloud-config`) to the VM through Linode's Metadata service,
  rendered with `userdata_template` when one is set. Found useful live: user
  data that points Ubuntu's security repository at `mirrors.linode.com` keeps
  the bootstrap's `apt-get update` from crawling when `security.ubuntu.com`
  is slow to reach.

### Changed

- Listing nodes reads IPs from the list response instead of fetching each
  Linode again (one API call per page instead of one per node).
- Uses the standard-library `ipaddress` module instead of `salt._compat`.
