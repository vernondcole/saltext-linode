r"""
The Linode Cloud Module
=======================

The Linode cloud module is used to interact with the Linode (Akamai Cloud)
API v4.

.. versionchanged:: saltext.linode 1.0.0
    Moved out of Salt core (removed in Salt 3008). Linode API v3, which Linode
    retired, is no longer supported; ``api_version`` defaults to ``v4``.

Provider
--------

The following provider parameters are supported:

- **apikey**: (required) A Linode API v4 personal access token.
- **password**: (required) The default root password to set on new VMs. Must
  meet Linode's password strength rules.
- **api_version**: (optional) Only ``v4`` is supported. Defaults to ``v4``.
- **poll_interval**: (optional) The rate of time in milliseconds to poll the
  Linode API for changes. Defaults to ``500``.
- **ratelimit_sleep**: (optional) Seconds to wait before retrying after the API
  rate limit is hit, when the response does not say how long to wait.
  Defaults to ``1``. Requests are retried at most 5 times.

Set up the provider configuration at ``/etc/salt/cloud.providers`` or
``/etc/salt/cloud.providers.d/linode.conf``:

.. code-block:: yaml

    my-linode-provider:
        driver: linode
        apikey: f4ZsmwtB1c7f85Jdu43RgXVDFlNjuJaeIYV8QMftTqKScEB2vSosFSr...
        password: F00barbaz

Profile
-------

The following profile parameters are supported:

- **size**: (required) A Linode instance type ID (e.g. ``g6-standard-2``).
  Run ``salt-cloud -f avail_sizes my-linode-provider`` for options.
- **location**: (required) A Linode region (e.g. ``us-east``).
  Run ``salt-cloud -f avail_locations my-linode-provider`` for options.
- **image**: (required) The image to deploy the boot disk from (e.g.
  ``linode/ubuntu24.04``); official images start with ``linode/``.
  Run ``salt-cloud -f avail_images my-linode-provider`` for options.
- **password**: (\*required) The root password for the VM. Must be provided at
  the profile or provider level.
- **assign_private_ip**: (optional) Whether to assign a private IP to the VM.
  Defaults to ``False``.
- **ssh_interface**: (optional) The interface to use for SSH: ``private_ips``
  or ``public_ips``. Defaults to ``public_ips``.
- **ssh_pubkey**: (optional) A public key to authorize for SSH on the VM.
- **ssh_key_files**: (optional) A list of public key files to authorize.
- **swap**: (optional) Swap partition size in MB. Defaults to ``256``.
- **clonefrom**: (optional) The name of an existing Linode to clone from.
- **userdata_file**: (optional) A file of user data (usually a cloud-init
  ``#cloud-config``) for the VM, passed through Linode's Metadata service.
  The image and region must support Metadata (Linode's own cloud-init images
  do). Rendered with ``userdata_template`` (profile or master setting) when
  one is set. Not used with ``clonefrom``.
- **userdata**: (optional) The same user data given inline instead of in a
  file. Set ``userdata`` or ``userdata_file``, not both.

Set up a profile configuration in ``/etc/salt/cloud.profiles.d/``:

.. code-block:: yaml

    my-linode-profile:
        # a minimal configuration
        provider: my-linode-provider
        size: g6-nanode-1
        image: linode/ubuntu24.04
        location: us-west

    my-linode-profile-advanced:
        provider: my-linode-provider
        size: g6-standard-2
        image: linode/debian12
        location: us-east
        password: bogus123X
        assign_private_ip: true
        ssh_interface: private_ips
        ssh_pubkey: ssh-ed25519 AAAAC3NzaC1lZDI1NTE5...
        swap: 512
        userdata_file: /etc/salt/cloud.userdata.d/linode-apt-mirror.yml

For example, this user data points Ubuntu's package and security
repositories at Linode's mirror, which keeps the bootstrap's
``apt-get update`` fast when ``security.ubuntu.com`` is slow to reach.
Linode's images set ``preserve_sources_list: true``, which makes cloud-init
ignore any mirror settings, so it must be turned off; ``primary`` must then
be given too, or cloud-init uses ``<region>.clouds.archive.ubuntu.com``:

.. code-block:: yaml

    #cloud-config
    apt:
      preserve_sources_list: false
      primary:
        - arches: [default]
          uri: http://mirrors.linode.com/ubuntu
      security:
        - arches: [default]
          uri: http://mirrors.linode.com/ubuntu

:depends: requests
"""

import base64
import ipaddress
import json
import logging
import pprint
import re
import time
from pathlib import Path

from salt import config
from salt.exceptions import SaltCloudConfigError
from salt.exceptions import SaltCloudException
from salt.exceptions import SaltCloudNotFound
from salt.exceptions import SaltCloudSystemExit

try:
    import requests

    HAS_REQUESTS = True
except ImportError:  # pragma: no cover
    HAS_REQUESTS = False

log = logging.getLogger(__name__)

__virtualname__ = "linode"

API_URL = "https://api.linode.com/v4"
# Linode's maximum page size; fewer round trips for large accounts.
PAGE_SIZE = 500
MAX_RATELIMIT_RETRIES = 5


def __virtual__():
    """
    Check for Linode configs.
    """
    if get_configured_provider() is False:
        return False

    if _get_dependencies() is False:
        return False

    return __virtualname__


def _get_active_provider_name():
    try:
        return __active_provider_name__.value()
    except AttributeError:
        return __active_provider_name__


def get_configured_provider():
    """
    Return the first configured instance.
    """
    return config.is_provider_configured(
        __opts__,
        _get_active_provider_name() or __virtualname__,
        ("apikey", "password"),
    )


def _get_dependencies():
    """
    Warn if dependencies aren't met.
    """
    deps = {"requests": HAS_REQUESTS}
    return config.check_driver_dependencies(__virtualname__, deps)


def _get_api_version():
    """
    Return the configured Linode API version. Only ``v4`` is supported.
    """
    version = config.get_cloud_config_value(
        "api_version",
        get_configured_provider(),
        __opts__,
        search_global=False,
        default="v4",
    )
    if str(version) != "v4":
        raise SaltCloudConfigError(
            f"Linode api_version {version!r} is not supported. Linode retired API v3; "
            "remove 'api_version' from the provider configuration (or set it to 'v4') "
            "and use a v4 personal access token."
        )
    return "v4"


def _get_cloud_interface():
    _get_api_version()
    return LinodeAPI()


def _get_api_key():
    """
    Return the configured Linode API key.
    """
    return config.get_cloud_config_value(
        "api_key",
        get_configured_provider(),
        __opts__,
        search_global=False,
        default=config.get_cloud_config_value(
            "apikey", get_configured_provider(), __opts__, search_global=False
        ),
    )


def _get_ratelimit_sleep():
    """
    Return the time to wait before retrying after a ratelimit has been enforced.
    """
    return config.get_cloud_config_value(
        "ratelimit_sleep",
        get_configured_provider(),
        __opts__,
        search_global=False,
        default=1,
    )


def _get_poll_interval():
    """
    Return the configured interval in milliseconds to poll the Linode API for changes at.
    """
    return config.get_cloud_config_value(
        "poll_interval",
        get_configured_provider(),
        __opts__,
        search_global=False,
        default=500,
    )


def _get_password(vm_):
    r"""
    Return the password to use for a VM.

    vm\_
        The configuration to obtain the password from.
    """
    return config.get_cloud_config_value(
        "password",
        vm_,
        __opts__,
        default=config.get_cloud_config_value("passwd", vm_, __opts__, search_global=False),
        search_global=False,
    )


def _get_private_ip(vm_):
    """
    Return True if a private ip address is requested
    """
    return config.get_cloud_config_value("assign_private_ip", vm_, __opts__, default=False)


def _get_ssh_key_files(vm_):
    """
    Return the configured file paths of the SSH keys.
    """
    return config.get_cloud_config_value(
        "ssh_key_files", vm_, __opts__, search_global=False, default=[]
    )


def _get_ssh_key(vm_):
    r"""
    Return the SSH pubkey.

    vm\_
        The configuration to obtain the public key from.
    """
    return config.get_cloud_config_value("ssh_pubkey", vm_, __opts__, search_global=False)


def _get_swap_size(vm_):
    r"""
    Returns the amount of swap space to be used in MB.

    vm\_
        The VM profile to obtain the swap size from.
    """
    return config.get_cloud_config_value("swap", vm_, __opts__, default=256)


def _get_ssh_keys(vm_):
    """
    Return all SSH keys from ``ssh_pubkey`` and ``ssh_key_files``.
    """
    ssh_keys = set()

    raw_pub_key = _get_ssh_key(vm_)
    if raw_pub_key is not None:
        ssh_keys.add(raw_pub_key)

    for file in (Path(f).expanduser() for f in _get_ssh_key_files(vm_)):
        # Read directly: Path.is_file() returns False on permission errors, which
        # hid the real cause when salt-cloud runs as a non-root ``user`` (e.g. salt)
        # and the key lives under /root.
        try:
            ssh_keys.add(file.read_text(encoding="utf-8").strip())
        except OSError as exc:
            raise SaltCloudSystemExit(
                f"Cannot read SSH key file {file}: {exc.strerror or exc}. Note that "
                "salt-cloud may run as the master's configured 'user', not root."
            ) from exc

    return sorted(ssh_keys)


def _get_userdata(vm_):
    """
    Return the profile's user data (``userdata_file`` or inline ``userdata``),
    rendered with ``userdata_template`` if one is set and base64-encoded for
    Linode's Metadata service, or ``None`` when there is none.
    """
    userdata = config.get_cloud_config_value(
        "userdata", vm_, __opts__, search_global=False, default=None
    )
    userdata_file = config.get_cloud_config_value(
        "userdata_file", vm_, __opts__, search_global=False, default=None
    )
    if userdata is not None and userdata_file is not None:
        raise SaltCloudConfigError("Set either 'userdata' or 'userdata_file', not both.")
    if userdata_file is not None:
        path = Path(userdata_file).expanduser()
        try:
            userdata = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise SaltCloudSystemExit(
                f"Cannot read userdata_file {path}: {exc.strerror or exc}. Note that "
                "salt-cloud may run as the master's configured 'user', not root."
            ) from exc
    if userdata is None:
        return None
    userdata = __utils__["cloud.userdata_template"](__opts__, vm_, userdata)
    return base64.b64encode(userdata.encode("utf-8")).decode("ascii")


def _get_ssh_interface(vm_):
    """
    Return the ssh_interface type to connect to. Either 'public_ips' (default)
    or 'private_ips'.
    """
    return config.get_cloud_config_value(
        "ssh_interface", vm_, __opts__, default="public_ips", search_global=False
    )


def _validate_name(name):
    """
    Checks if the provided name fits Linode's labeling parameters.

    .. versionadded:: 2015.5.6

    name
        The VM name to validate
    """
    name = str(name)
    name_length = len(name)
    regex = re.compile(r"^[a-zA-Z0-9][A-Za-z0-9_-]*[a-zA-Z0-9]$")

    if name_length < 3 or name_length > 48:
        ret = False
    elif not re.match(regex, name):
        ret = False
    else:
        ret = True

    if ret is False:
        log.warning(
            "A Linode label may only contain ASCII letters or numbers, dashes, and "
            "underscores, must begin and end with letters or numbers, and be at least "
            "three characters in length."
        )

    return ret


def _split_ips(addresses):
    """
    Split a list of IPv4 addresses into ``(public, private)`` lists.
    """
    public = []
    private = []
    for addr in addresses or []:
        if ipaddress.ip_address(addr).is_private:
            private.append(addr)
        else:
            public.append(addr)
    return public, private


class LinodeAPI:
    """
    Linode API v4 client used by the salt-cloud functions below.
    """

    def _query(self, path=None, method="GET", data=None, headers=None, params=None):
        """
        Make a call to the Linode API.
        """
        api_key = _get_api_key()

        if headers is None:
            headers = {}
        headers["Authorization"] = f"Bearer {api_key}"
        headers["Content-Type"] = "application/json"
        headers["User-Agent"] = "salt-cloud-linode"

        url = f"{API_URL}{path}"
        decode = method != "DELETE"

        log.debug("Linode API request: %s %s", method, url)
        if data is not None:
            log.trace("Linode API request body: %s", data)

        retries = 0
        while True:
            try:
                result = requests.request(
                    method, url, json=data, headers=headers, params=params, timeout=120
                )
                log.debug("Linode API response status code: %d", result.status_code)
                log.trace("Linode API response body: %s", result.text)
                result.raise_for_status()
                break
            except requests.exceptions.HTTPError as exc:
                err_response = exc.response
                if err_response.status_code == 429 and retries < MAX_RATELIMIT_RETRIES:
                    retries += 1
                    wait = self._retry_after(err_response)
                    log.debug(
                        "Linode API rate limit hit; retry %d/%d in %s seconds",
                        retries,
                        MAX_RATELIMIT_RETRIES,
                        wait,
                    )
                    time.sleep(wait)
                    continue
                raise SaltCloudSystemExit(self._error_message(err_response)) from exc
            except requests.exceptions.RequestException as exc:
                raise SaltCloudSystemExit(f"Linode API request failed: {exc}") from exc

        if decode:
            return self._get_response_json(result)
        return result

    @staticmethod
    def _retry_after(response):
        """
        Seconds to wait before retrying a rate-limited request.
        """
        try:
            return max(float(response.headers.get("Retry-After")), 0)
        except (TypeError, ValueError):
            return _get_ratelimit_sleep()

    def _error_message(self, response):
        """
        Build a readable error from an API error response.
        """
        err_data = self._get_response_json(response)
        if isinstance(err_data, dict):
            if "error" in err_data:
                return f"Linode API reported error: {err_data['error']}"
            if "errors" in err_data:
                errors = []
                for error in err_data["errors"]:
                    if "field" in error:
                        errors.append(f"field '{error.get('field')}': {error.get('reason')}")
                    else:
                        errors.append(str(error.get("reason")))
                return f"Linode API reported error(s): {', '.join(errors)}"
        # Not JSON, or no error details: use the HTTP status text.
        return f"Linode API error occurred: {response.status_code} {response.reason}"

    def _get_all(self, path, headers=None):
        """
        Return every item from a paginated list endpoint.
        """
        items = []
        page = 1
        while True:
            response = self._query(
                path, headers=headers, params={"page": page, "page_size": PAGE_SIZE}
            )
            items.extend(response.get("data", []))
            if page >= int(response.get("pages", 1) or 1):
                return items
            page += 1

    def avail_images(self):
        return {image["id"]: image for image in self._get_all("/images")}

    def avail_locations(self):
        return {region["id"]: region for region in self._get_all("/regions")}

    def avail_sizes(self):
        return {itype["id"]: itype for itype in self._get_all("/linode/types")}

    def boot(self, name=None, kwargs=None):
        kwargs = kwargs or {}
        instance = self.get_linode(kwargs={"linode_id": kwargs.get("linode_id"), "name": name})
        config_id = kwargs.get("config_id")
        check_running = kwargs.get("check_running", True)
        linode_id = instance.get("id")
        name = instance.get("label")

        if check_running and instance["status"] == "running":
            raise SaltCloudSystemExit(
                f"Cannot boot Linode {name} ({linode_id}). Linode {name} is already running."
            )

        self._query(
            f"/linode/instances/{linode_id}/boot",
            method="POST",
            data={"config_id": config_id},
        )

        self._wait_for_linode_status(linode_id, "running")
        return True

    def clone(self, kwargs=None):
        kwargs = kwargs or {}
        linode_id = kwargs.get("linode_id")
        location = kwargs.get("location")
        size = kwargs.get("size")
        label = kwargs.get("label")

        for old, new in (("datacenter_id", "location"), ("plan_id", "size")):
            if old in kwargs:
                log.warning(
                    "The '%s' argument was only used by the retired Linode API v3 and is "
                    "ignored. Use '%s' instead.",
                    old,
                    new,
                )

        if None in (linode_id, location, size):
            raise SaltCloudSystemExit(
                "The clone function requires a 'linode_id', 'location', and 'size' to be provided."
            )

        data = {"region": location, "type": size}
        if label:
            data["label"] = label
        return self._query(f"/linode/instances/{linode_id}/clone", method="POST", data=data)

    def create_config(self, kwargs=None):
        kwargs = kwargs or {}
        name = kwargs.get("name")
        linode_id = kwargs.get("linode_id")
        root_disk_id = kwargs.get("root_disk_id")
        swap_disk_id = kwargs.get("swap_disk_id")
        data_disk_id = kwargs.get("data_disk_id")

        if None in (name, linode_id, root_disk_id, swap_disk_id):
            raise SaltCloudSystemExit(
                "The create_config function requires a 'name', 'linode_id', "
                "'root_disk_id', and 'swap_disk_id'."
            )

        devices = {
            "sda": {"disk_id": int(root_disk_id)},
            "sdb": {"disk_id": int(data_disk_id)} if data_disk_id is not None else None,
            "sdc": {"disk_id": int(swap_disk_id)},
        }

        return self._query(
            f"/linode/instances/{linode_id}/configs",
            method="POST",
            data={"label": name, "devices": devices},
        )

    def create(self, vm_):
        name = vm_["name"]

        if not _validate_name(name):
            return False

        __utils__["cloud.fire_event"](
            "event",
            "starting create",
            f"salt/cloud/{name}/creating",
            args=__utils__["cloud.filter_event"](
                "creating", vm_, ["name", "profile", "provider", "driver"]
            ),
            sock_dir=__opts__["sock_dir"],
            transport=__opts__["transport"],
        )

        log.info("Creating Cloud VM %s", name)

        pub_ssh_keys = _get_ssh_keys(vm_)
        ssh_interface = _get_ssh_interface(vm_)
        use_private_ip = ssh_interface == "private_ips"
        assign_private_ip = _get_private_ip(vm_) or use_private_ip
        password = _get_password(vm_)
        swap_size = _get_swap_size(vm_)
        userdata = _get_userdata(vm_)

        clonefrom_name = vm_.get("clonefrom")
        should_clone = bool(clonefrom_name)
        if should_clone and userdata is not None:
            log.warning("Ignoring user data for %s: it is not used with clonefrom", name)

        if should_clone:
            # Clone into a new Linode that carries the requested name.
            clone_linode = self.get_linode(kwargs={"name": clonefrom_name})
            result = self.clone(
                kwargs={
                    "linode_id": clone_linode["id"],
                    "location": clone_linode["region"],
                    "size": clone_linode["type"],
                    "label": name,
                }
            )

            if assign_private_ip:
                self._query(
                    "/networking/ips",
                    method="POST",
                    data={"type": "ipv4", "public": False, "linode_id": result["id"]},
                )
        else:
            data = {
                "label": name,
                "type": vm_.get("size"),
                "region": vm_.get("location"),
                "private_ip": assign_private_ip,
                "booted": True,
                "root_pass": password,
                "authorized_keys": pub_ssh_keys,
                "image": vm_.get("image"),
                "swap_size": swap_size,
            }
            if userdata is not None:
                data["metadata"] = {"user_data": userdata}
            result = self._query("/linode/instances", method="POST", data=data)

        linode_id = result.get("id")

        # Wait for the Linode to be created.
        self._wait_for_event("linode_create", "linode", linode_id, "finished")
        log.debug("linode '%s' has been created", name)

        if should_clone:
            self.boot(kwargs={"linode_id": linode_id})

        # Wait for the Linode to finish booting, then read its final state.
        self._wait_for_linode_status(linode_id, "running")
        instance = self._get_linode_by_id(linode_id)
        public_ips, private_ips = _split_ips(instance.get("ipv4"))

        data = {
            "id": linode_id,
            "name": instance["label"],
            "size": instance["type"],
            "state": instance["status"],
            "ipv4": instance["ipv4"],
            "ipv6": instance["ipv6"],
            "public_ips": public_ips,
            "private_ips": private_ips,
        }

        ips = private_ips if use_private_ip else public_ips
        if not ips:
            raise SaltCloudSystemExit(
                f"Linode {name} ({linode_id}) has no {ssh_interface.replace('_', ' ')} to "
                "connect to over SSH."
            )
        vm_["ssh_host"] = ips[0]

        __utils__["cloud.fire_event"](
            "event",
            "waiting for ssh",
            f"salt/cloud/{name}/waiting_for_ssh",
            sock_dir=__opts__["sock_dir"],
            args={"ip_address": vm_["ssh_host"]},
            transport=__opts__["transport"],
        )

        ret = __utils__["cloud.bootstrap"](vm_, __opts__)
        ret.update(data)

        log.info("Created Cloud VM '%s'", name)
        log.debug("'%s' VM creation details:\n%s", name, pprint.pformat(data))

        __utils__["cloud.fire_event"](
            "event",
            "created instance",
            f"salt/cloud/{name}/created",
            args=__utils__["cloud.filter_event"](
                "created", vm_, ["name", "profile", "provider", "driver"]
            ),
            sock_dir=__opts__["sock_dir"],
            transport=__opts__["transport"],
        )

        return ret

    def destroy(self, name):
        __utils__["cloud.fire_event"](
            "event",
            "destroying instance",
            f"salt/cloud/{name}/destroying",
            args={"name": name},
            sock_dir=__opts__["sock_dir"],
            transport=__opts__["transport"],
        )

        instance = self._get_linode_by_name(name)
        self._query(f"/linode/instances/{instance['id']}", method="DELETE")

        __utils__["cloud.fire_event"](
            "event",
            "destroyed instance",
            f"salt/cloud/{name}/destroyed",
            args={"name": name},
            sock_dir=__opts__["sock_dir"],
            transport=__opts__["transport"],
        )

        if __opts__.get("update_cachedir", False) is True:
            __utils__["cloud.delete_minion_cachedir"](
                name, _get_active_provider_name().split(":")[0], __opts__
            )

        # salt-cloud only removes the minion key when destroy returns a truthy value.
        return {"Destroyed": f"{name} was destroyed."}

    def get_config_id(self, kwargs=None):
        kwargs = kwargs or {}
        linode_id = kwargs.get("linode_id")

        if kwargs.get("name") is None and linode_id is None:
            raise SaltCloudSystemExit(
                "The get_config_id function requires either a 'name' or a 'linode_id' "
                "to be provided."
            )

        if linode_id is None:
            linode_id = self.get_linode(kwargs=kwargs).get("id")

        configs = self._get_all(f"/linode/instances/{linode_id}/configs")
        if not configs:
            raise SaltCloudNotFound(f"Linode {linode_id} has no configuration profiles.")
        return {"config_id": configs[0]["id"]}

    def get_linode(self, kwargs=None):
        kwargs = kwargs or {}
        linode_id = kwargs.get("linode_id")
        name = kwargs.get("name")

        if linode_id is not None:
            return self._get_linode_by_id(linode_id)
        if name is not None:
            return self._get_linode_by_name(name)

        raise SaltCloudSystemExit(
            "The get_linode function requires either a 'name' or a 'linode_id'."
        )

    def list_nodes_min(self):
        return {
            instance["label"]: {"id": instance["id"], "state": instance["status"]}
            for instance in self._get_all("/linode/instances")
        }

    def list_nodes_full(self):
        return self._list_linodes(full=True)

    def list_nodes(self):
        return self._list_linodes()

    def list_nodes_select(self, call):
        return __utils__["cloud.list_nodes_select"](
            self.list_nodes_full(),
            __opts__["query.selection"],
            call,
        )

    def reboot(self, name):
        linode_id = self._get_linode_by_name(name)["id"]
        self._query(f"/linode/instances/{linode_id}/reboot", method="POST")
        return self._wait_for_linode_status(linode_id, "running")

    def show_instance(self, name):
        instance = self._get_linode_by_name(name)
        public_ips, private_ips = _split_ips(instance.get("ipv4"))
        return {
            "id": instance["id"],
            "image": instance["image"],
            "name": instance["label"],
            "size": instance["type"],
            "state": instance["status"],
            "public_ips": public_ips,
            "private_ips": private_ips,
        }

    def show_pricing(self, kwargs=None):
        kwargs = kwargs or {}
        profile = __opts__["profiles"].get(kwargs.get("profile"), {})
        if not profile:
            raise SaltCloudNotFound("The requested profile was not found.")

        # Make sure the profile belongs to Linode
        comps = profile.get("provider", "0:0").split(":")
        if len(comps) < 2 or comps[1] != "linode":
            raise SaltCloudException("The requested profile does not belong to Linode.")

        pricing = self._get_linode_type(profile["size"]).get("price", {})
        per_hour = pricing["hourly"]
        per_month = pricing["monthly"]

        return {
            profile.get("profile", kwargs["profile"]): {
                "per_hour": per_hour,
                "per_day": per_hour * 24,
                "per_week": per_hour * 24 * 7,
                "per_month": per_month,
                "per_year": per_month * 12,
            }
        }

    def start(self, name):
        instance = self._get_linode_by_name(name)
        linode_id = instance["id"]

        if instance["status"] == "running":
            return {
                "success": True,
                "action": "start",
                "state": "Running",
                "msg": "Machine already running",
            }

        self._query(f"/linode/instances/{linode_id}/boot", method="POST")
        self._wait_for_linode_status(linode_id, "running")
        return {"success": True, "state": "Running", "action": "start"}

    def stop(self, name):
        instance = self._get_linode_by_name(name)
        linode_id = instance["id"]

        if instance["status"] == "offline":
            return {
                "success": True,
                "action": "stop",
                "state": "Stopped",
                "msg": "Machine already stopped",
            }

        self._query(f"/linode/instances/{linode_id}/shutdown", method="POST")
        self._wait_for_linode_status(linode_id, "offline")
        return {"success": True, "state": "Stopped", "action": "stop"}

    def _get_linode_by_id(self, linode_id):
        return self._query(f"/linode/instances/{linode_id}")

    def _get_linode_by_name(self, name):
        headers = {"X-Filter": json.dumps({"label": name}, separators=(",", ":"))}
        for instance in self._get_all("/linode/instances", headers=headers):
            if instance["label"] == name:
                return instance
        raise SaltCloudNotFound(f"The specified name, {name}, could not be found.")

    def _list_linodes(self, full=False):
        ret = {}
        for instance in self._get_all("/linode/instances"):
            public_ips, private_ips = _split_ips(instance.get("ipv4"))
            node = {
                "id": instance["id"],
                "image": instance["image"],
                "name": instance["label"],
                "size": instance["type"],
                "state": instance["status"],
                "public_ips": public_ips,
                "private_ips": private_ips,
            }
            if full:
                node["extra"] = instance
            ret[instance["label"]] = node
        return ret

    def _get_linode_type(self, linode_type):
        return self._query(f"/linode/types/{linode_type}")

    def _poll(self, description, getter, condition, timeout=None, poll_interval=None):
        """
        Call ``getter`` until ``condition(result)`` is true or ``timeout`` seconds pass.
        """
        if poll_interval is None:
            poll_interval = _get_poll_interval()
        if timeout is None:
            timeout = 120

        times = (timeout * 1000) / poll_interval
        curr = 0

        while True:
            curr += 1
            if condition(getter()):
                return True
            if curr > times:
                raise SaltCloudException(f"timed out: polling for {description}")
            time.sleep(poll_interval / 1000)
            log.info("retrying: polling for %s...", description)

    def _wait_for_entity_status(
        self, getter, status, entity_name="item", identifier="some", timeout=None
    ):
        return self._poll(
            f"{entity_name} (id={identifier}) status to be '{status}'",
            getter,
            lambda item: item.get("status") == status,
            timeout=timeout,
        )

    def _wait_for_linode_status(self, linode_id, status, timeout=None):
        return self._wait_for_entity_status(
            lambda: self._get_linode_by_id(linode_id),
            status,
            entity_name="linode",
            identifier=linode_id,
            timeout=timeout,
        )

    @staticmethod
    def _check_event_status(event, desired_status):
        status = event.get("status")
        if status == "failed":
            entity = event.get("entity") or {}
            raise SaltCloudSystemExit(
                f"event {event.get('action')} for {entity.get('type')} "
                f"(id={entity.get('id')}) failed"
            )
        return status == desired_status

    def _wait_for_event(self, action, entity, entity_id, status, timeout=None):
        event_filter = {
            "+order_by": "created",
            "+order": "desc",
            "seen": False,
            "action": action,
            "entity.id": entity_id,
            "entity.type": entity,
        }
        last_event = None

        def condition(event):
            return self._check_event_status(event, status)

        while True:
            if last_event is not None:
                event_filter["+gt"] = last_event
            filter_json = json.dumps(event_filter, separators=(",", ":"))
            result = self._query("/account/events", headers={"X-Filter": filter_json})
            events = result.get("data", [])

            if not events:
                return False

            for event in events:
                event_id = event.get("id")
                event_entity = event.get("entity")
                last_event = event_id
                if not event_entity:
                    continue

                if not (
                    event_entity["type"] == entity
                    and event_entity["id"] == entity_id
                    and event.get("action") == action
                ):
                    continue

                if condition(event):
                    return True

                return self._poll(
                    f"event {event_id} to be '{status}'",
                    lambda eid=event_id: self._query(f"/account/events/{eid}"),
                    condition,
                    timeout=timeout,
                )

    @staticmethod
    def _get_response_json(response):
        try:
            return response.json()
        except ValueError:
            return None


def avail_images(call=None):
    """
    Return available Linode images.

    CLI Example:

    .. code-block:: bash

        salt-cloud --list-images my-linode-config
        salt-cloud -f avail_images my-linode-config
    """
    if call == "action":
        raise SaltCloudException("The avail_images function must be called with -f or --function.")
    return _get_cloud_interface().avail_images()


def avail_locations(call=None):
    """
    Return available Linode regions.

    CLI Example:

    .. code-block:: bash

        salt-cloud --list-locations my-linode-config
        salt-cloud -f avail_locations my-linode-config
    """
    if call == "action":
        raise SaltCloudException(
            "The avail_locations function must be called with -f or --function."
        )
    return _get_cloud_interface().avail_locations()


def avail_sizes(call=None):
    """
    Return available Linode instance types.

    CLI Example:

    .. code-block:: bash

        salt-cloud --list-sizes my-linode-config
        salt-cloud -f avail_sizes my-linode-config
    """
    if call == "action":
        raise SaltCloudException("The avail_sizes function must be called with -f or --function.")
    return _get_cloud_interface().avail_sizes()


def boot(name=None, kwargs=None, call=None):
    """
    Boot a Linode.

    name
        The name of the Linode to boot. Can be used instead of ``linode_id``.

    linode_id
        The ID of the Linode to boot. If provided, will be used as an
        alternative to ``name`` and reduces the number of API calls to
        Linode by one. Will be preferred over ``name``.

    config_id
        The ID of the Config to boot. Required.

    check_running
        Defaults to True. If set to False, overrides the call to check if
        the VM is running before calling the boot API call.

    Can be called as an action (which requires a name):

    .. code-block:: bash

        salt-cloud -a boot my-instance config_id=10

    ...or as a function (which requires either a name or linode_id):

    .. code-block:: bash

        salt-cloud -f boot my-linode-config name=my-instance config_id=10
        salt-cloud -f boot my-linode-config linode_id=1225876 config_id=10
    """
    kwargs = kwargs or {}
    if name is None and call == "action":
        raise SaltCloudSystemExit("The boot action requires a 'name'.")

    if call == "function":
        name = kwargs.get("name")

    if name is None and kwargs.get("linode_id") is None:
        raise SaltCloudSystemExit("The boot function requires either a 'name' or a 'linode_id'.")

    return _get_cloud_interface().boot(name=name, kwargs=kwargs)


def clone(kwargs=None, call=None):
    """
    Clone a Linode.

    linode_id
        The ID of the Linode to clone. Required.

    location
        The region of the new Linode. Required.

    size
        The instance type of the new Linode (must be at least as large as the
        clone source). Required.

    label
        The label (name) for the new Linode. Optional.

    CLI Example:

    .. code-block:: bash

        salt-cloud -f clone my-linode-config linode_id=1234567 location=us-east size=g6-standard-1
    """
    if call == "action":
        raise SaltCloudSystemExit("The clone function must be called with -f or --function.")

    return _get_cloud_interface().clone(kwargs=kwargs)


def create(vm_):
    """
    Create a single Linode VM.
    """
    try:
        # Check for required profile parameters before sending any API calls.
        if (
            vm_["profile"]
            and config.is_profile_configured(
                __opts__,
                _get_active_provider_name() or "linode",
                vm_["profile"],
                vm_=vm_,
            )
            is False
        ):
            return False
    except AttributeError:
        pass

    return _get_cloud_interface().create(vm_)


def create_config(kwargs=None, call=None):
    """
    Creates a Linode Configuration Profile.

    name
        The name of the VM to create the config for.

    linode_id
        The ID of the Linode to create the configuration for.

    root_disk_id
        The Root Disk ID to be used for this config.

    swap_disk_id
        The Swap Disk ID to be used for this config.

    data_disk_id
        The Data Disk ID to be used for this config.
    """
    if call == "action":
        raise SaltCloudSystemExit(
            "The create_config function must be called with -f or --function."
        )
    return _get_cloud_interface().create_config(kwargs=kwargs)


def destroy(name, call=None):
    """
    Destroys a Linode by name.

    name
        The name of VM to be be destroyed.

    CLI Example:

    .. code-block:: bash

        salt-cloud -d vm_name
    """
    if call == "function":
        raise SaltCloudException(
            "The destroy action must be called with -d, --destroy, -a or --action."
        )
    return _get_cloud_interface().destroy(name)


def get_config_id(kwargs=None, call=None):
    """
    Returns a config_id for a given linode.

    .. versionadded:: 2015.8.0

    name
        The name of the Linode for which to get the config_id. Can be used instead
        of ``linode_id``.

    linode_id
        The ID of the Linode for which to get the config_id. Can be used instead
        of ``name``.

    CLI Example:

    .. code-block:: bash

        salt-cloud -f get_config_id my-linode-config name=my-linode
        salt-cloud -f get_config_id my-linode-config linode_id=1234567
    """
    if call == "action":
        raise SaltCloudException("The get_config_id function must be called with -f or --function.")
    return _get_cloud_interface().get_config_id(kwargs=kwargs)


def get_linode(kwargs=None, call=None):
    """
    Returns data for a single named Linode.

    name
        The name of the Linode for which to get data. Can be used instead
        ``linode_id``. Note this will induce an additional API call
        compared to using ``linode_id``.

    linode_id
        The ID of the Linode for which to get data. Can be used instead of
        ``name``.

    CLI Example:

    .. code-block:: bash

        salt-cloud -f get_linode my-linode-config name=my-instance
        salt-cloud -f get_linode my-linode-config linode_id=1234567
    """
    if call == "action":
        raise SaltCloudSystemExit("The get_linode function must be called with -f or --function.")
    return _get_cloud_interface().get_linode(kwargs=kwargs)


def list_nodes(call=None):
    """
    Returns a list of linodes, keeping only a brief listing.

    CLI Example:

    .. code-block:: bash

        salt-cloud -Q
        salt-cloud --query
        salt-cloud -f list_nodes my-linode-config
    """
    if call == "action":
        raise SaltCloudException("The list_nodes function must be called with -f or --function.")
    return _get_cloud_interface().list_nodes()


def list_nodes_full(call=None):
    """
    List linodes, with all available information.

    CLI Example:

    .. code-block:: bash

        salt-cloud -F
        salt-cloud --full-query
        salt-cloud -f list_nodes_full my-linode-config
    """
    if call == "action":
        raise SaltCloudException(
            "The list_nodes_full function must be called with -f or --function."
        )
    return _get_cloud_interface().list_nodes_full()


def list_nodes_min(call=None):
    """
    Return a list of the VMs that are on the provider. Only a list of VM names and
    their state is returned. This is the minimum amount of information needed to
    check for existing VMs.

    .. versionadded:: 2015.8.0

    CLI Example:

    .. code-block:: bash

        salt-cloud -f list_nodes_min my-linode-config
        salt-cloud --function list_nodes_min my-linode-config
    """
    if call == "action":
        raise SaltCloudSystemExit(
            "The list_nodes_min function must be called with -f or --function."
        )
    return _get_cloud_interface().list_nodes_min()


def list_nodes_select(call=None):
    """
    Return a list of the VMs that are on the provider, with select fields.
    """
    return _get_cloud_interface().list_nodes_select(call)


def reboot(name, call=None):
    """
    Reboot a linode.

    .. versionadded:: 2015.8.0

    name
        The name of the VM to reboot.

    CLI Example:

    .. code-block:: bash

        salt-cloud -a reboot vm_name
    """
    if call != "action":
        raise SaltCloudException("The reboot action must be called with -a or --action.")
    return _get_cloud_interface().reboot(name)


def show_instance(name, call=None):
    """
    Displays details about a particular Linode VM.

    .. versionadded:: 2015.8.0

    name
        The name of the VM for which to display details.

    CLI Example:

    .. code-block:: bash

        salt-cloud -a show_instance vm_name
    """
    if call != "action":
        raise SaltCloudException("The show_instance action must be called with -a or --action.")
    return _get_cloud_interface().show_instance(name)


def show_pricing(kwargs=None, call=None):
    """
    Show pricing for a particular profile, from the Linode API's type pricing.

    .. versionadded:: 2015.8.0

    CLI Example:

    .. code-block:: bash

        salt-cloud -f show_pricing my-linode-config profile=my-linode-profile
    """
    if call != "function":
        raise SaltCloudException("The show_pricing function must be called with -f or --function.")
    return _get_cloud_interface().show_pricing(kwargs=kwargs)


def start(name, call=None):
    """
    Start a VM in Linode.

    name
        The name of the VM to start.

    CLI Example:

    .. code-block:: bash

        salt-cloud -a start vm_name
    """
    if call != "action":
        raise SaltCloudException("The start action must be called with -a or --action.")
    return _get_cloud_interface().start(name)


def stop(name, call=None):
    """
    Stop a VM in Linode.

    name
        The name of the VM to stop.

    CLI Example:

    .. code-block:: bash

        salt-cloud -a stop vm_name
    """
    if call != "action":
        raise SaltCloudException("The stop action must be called with -a or --action.")
    return _get_cloud_interface().stop(name)
