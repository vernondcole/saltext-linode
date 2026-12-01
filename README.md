# saltext-linode

A `salt-cloud` driver for [Linode](https://www.linode.com/) (Akamai Cloud),
using Linode API v4. It used to ship in Salt core as
`salt.cloud.clouds.linode` and was removed in Salt 3008.

| Salt version | Where the driver lives |
|---|---|
| 3006.x, 3007.x | Built into Salt (don't install this extension) |
| 3008+ | This extension |

## Installation

On the salt-cloud controller (usually the Salt master):

```bash
salt-pip install saltext.linode   # onedir packages
# or
pip install saltext.linode
```

## Configuration

Create a Linode API v4 [personal access token](https://techdocs.akamai.com/linode-api/reference/get-started#personal-access-tokens)
with read/write access to Linodes (and Events, IPs if you use private IPs).

### Provider

```yaml
# /etc/salt/cloud.providers.d/linode.conf
my-linode-provider:
  driver: linode
  apikey: <personal access token>
  password: <default root password for new Linodes>
  # poll_interval: 500     # ms between status polls
  # ratelimit_sleep: 1     # s to wait on HTTP 429 without Retry-After (max 5 retries)
```

### Profile

```yaml
# /etc/salt/cloud.profiles.d/linode.conf
linode-nano:
  provider: my-linode-provider
  size: g6-nanode-1            # salt-cloud --list-sizes my-linode-provider
  image: linode/ubuntu24.04    # salt-cloud --list-images my-linode-provider
  location: us-west            # salt-cloud --list-locations my-linode-provider
  # ssh_pubkey: ssh-ed25519 AAAA...
  # ssh_key_files: [/root/.ssh/id_ed25519.pub]
  # assign_private_ip: true
  # ssh_interface: private_ips # bootstrap over the private network
  # swap: 512
  # clonefrom: my-golden-linode
```

## Usage

```bash
salt-cloud -p linode-nano web1     # create, bootstrap and accept the key
salt-cloud -Q                      # list
salt-cloud -a reboot web1
salt-cloud -d web1                 # destroy and remove the minion key
salt-cloud -f show_pricing my-linode-provider profile=linode-nano
```

## Upgrading from the Salt core driver

- **API v3 is gone.** Linode retired it, and this driver only speaks v4.
  `api_version` now defaults to `v4`; `api_version: v3` is an error. If you
  were still on v3: create a v4 token, and change profiles to v4 IDs
  (`size: g6-nanode-1`, not `Nanode 1GB`; `location: us-east`, not
  `Newark, NJ, USA`; `image: linode/debian12`, not `Debian 12`).
- `disk_size` (v3 only) is ignored, and the `get_plan_id` function is removed.
  Use `salt-cloud --list-sizes`.

## License

Apache-2.0. Derived from the driver in the Salt Project; see `NOTICE`.
