# Fake API handlers mirror requests.request's signature and ignore some arguments.
# pylint: disable=unused-argument
import base64
import json
from unittest.mock import MagicMock
from unittest.mock import patch

import pytest
import requests
from salt.exceptions import SaltCloudConfigError
from salt.exceptions import SaltCloudException
from salt.exceptions import SaltCloudNotFound
from salt.exceptions import SaltCloudSystemExit

from saltext.linode.clouds import linode

PROVIDER = {"driver": "linode", "apikey": "secret-token", "password": "F00barbaz"}


@pytest.fixture
def opts():
    return {
        "sock_dir": "/tmp",
        "transport": "zeromq",
        "providers": {"my-linode": {"linode": dict(PROVIDER)}},
        "profiles": {
            "nano": {"profile": "nano", "provider": "my-linode:linode", "size": "g6-nanode-1"}
        },
        "query.selection": ["id", "state"],
    }


@pytest.fixture
def utils():
    return {
        "cloud.fire_event": MagicMock(),
        "cloud.filter_event": MagicMock(return_value={}),
        "cloud.bootstrap": MagicMock(return_value={"deployed": True}),
        "cloud.delete_minion_cachedir": MagicMock(),
        "cloud.list_nodes_select": MagicMock(return_value={}),
        "cloud.userdata_template": MagicMock(side_effect=lambda _opts, _vm, data: data),
    }


@pytest.fixture(autouse=True)
def dunders(monkeypatch, opts, utils):
    monkeypatch.setattr(linode, "__opts__", opts, raising=False)
    monkeypatch.setattr(linode, "__utils__", utils, raising=False)
    monkeypatch.setattr(linode, "__active_provider_name__", "my-linode:linode", raising=False)
    monkeypatch.setattr(linode.time, "sleep", lambda _s: None)


def _response(status=200, body=None, headers=None):
    resp = requests.models.Response()
    resp.status_code = status
    resp.reason = {200: "OK", 404: "Not Found", 429: "Too Many Requests"}.get(status, "Error")
    resp._content = json.dumps(body if body is not None else {}).encode()  # noqa: SLF001
    resp.headers.update(headers or {})
    return resp


class FakeAPI:
    """Route (method, path) to handlers and record every call."""

    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def __call__(self, method, url, json=None, headers=None, params=None, timeout=None):
        path = url.removeprefix(linode.API_URL)
        self.calls.append(
            {"method": method, "path": path, "json": json, "headers": headers, "params": params}
        )
        handler = self.routes.get((method, path))
        if handler is None:
            raise AssertionError(f"unexpected API call {method} {path}")
        result = handler(params=params, json=json, headers=headers)
        return result if isinstance(result, requests.models.Response) else _response(body=result)

    def paths(self, method=None):
        return [c["path"] for c in self.calls if method in (None, c["method"])]


def _api(routes):
    fake = FakeAPI(routes)
    return patch.object(linode.requests, "request", side_effect=fake), fake


def _instance(linode_id=1, label="web1", status="running", ipv4=("45.79.10.5", "192.168.130.9")):
    return {
        "id": linode_id,
        "label": label,
        "status": status,
        "type": "g6-nanode-1",
        "region": "us-west",
        "image": "linode/ubuntu24.04",
        "ipv4": list(ipv4),
        "ipv6": "2600:3c01::f03c:1/128",
    }


def _page(items, page=1, pages=1):
    return {"data": items, "page": page, "pages": pages, "results": len(items)}


# --- _validate_name (ported from Salt core) ---------------------------------


@pytest.mark.parametrize("name", ["-foo", "_foo", "foo-", "foo_", "", "ab", "foo;bar", "fooàbar"])
def test_validate_name_invalid(name):
    assert linode._validate_name(name) is False


@pytest.mark.parametrize("name", ["abc", "foo123bar", "foo-bar", "foo_bar", "1foo", "foo0"])
def test_validate_name_valid(name):
    assert linode._validate_name(name) is True


def test_validate_name_length_limits():
    long_name = "1111-2222-3333-4444-5555-6666-7777-8888-9999-111"
    assert len(long_name) == 48
    assert linode._validate_name(long_name) is True
    assert linode._validate_name(long_name + "1") is False


# --- configuration ------------------------------------------------------------


def test_api_version_defaults_to_v4():
    assert linode._get_api_version() == "v4"


def test_api_v3_is_rejected_clearly(opts):
    opts["providers"]["my-linode"]["linode"]["api_version"] = "v3"
    with pytest.raises(SaltCloudConfigError, match="retired API v3"):
        linode.list_nodes()


# --- API client -----------------------------------------------------------------


def test_get_all_follows_pagination():
    pages = {1: _page([{"id": "a"}], 1, 2), 2: _page([{"id": "b"}], 2, 2)}
    patcher, fake = _api({("GET", "/images"): lambda params, **_: pages[params["page"]]})
    with patcher:
        assert list(linode.avail_images()) == ["a", "b"]
    assert [c["params"]["page"] for c in fake.calls] == [1, 2]
    assert fake.calls[0]["headers"]["Authorization"] == "Bearer secret-token"


def test_rate_limit_retries_honor_retry_after_and_stop(monkeypatch):
    slept = []
    monkeypatch.setattr(linode.time, "sleep", slept.append)
    attempts = iter([_response(429, headers={"Retry-After": "3"}), _page([])])
    patcher, _ = _api({("GET", "/regions"): lambda **_: next(attempts)})
    with patcher:
        assert linode.avail_locations() == {}
    assert slept == [3.0]

    patcher, fake = _api({("GET", "/regions"): lambda **_: _response(429)})
    with patcher, pytest.raises(SaltCloudSystemExit, match="429"):
        linode.avail_locations()
    assert len(fake.calls) == linode.MAX_RATELIMIT_RETRIES + 1


def test_api_field_errors_are_reported():
    body = {"errors": [{"field": "root_pass", "reason": "Password does not meet strength"}]}
    patcher, _ = _api({("GET", "/linode/types"): lambda **_: _response(400, body)})
    with patcher, pytest.raises(SaltCloudSystemExit, match="field 'root_pass': Password"):
        linode.avail_sizes()


def test_connection_errors_become_salt_errors():
    def boom(**_):
        raise requests.exceptions.ConnectionError("no route")

    patcher, _ = _api({("GET", "/regions"): boom})
    with patcher, pytest.raises(SaltCloudSystemExit, match="request failed"):
        linode.avail_locations()


# --- queries ----------------------------------------------------------------------


def test_list_nodes_uses_ips_from_list_without_per_node_calls():
    instances = [_instance(1, "web1"), _instance(2, "db1", ipv4=("192.168.140.2",))]
    patcher, fake = _api({("GET", "/linode/instances"): lambda **_: _page(instances)})
    with patcher:
        nodes = linode.list_nodes()
    assert nodes["web1"]["public_ips"] == ["45.79.10.5"]
    assert nodes["web1"]["private_ips"] == ["192.168.130.9"]
    assert nodes["db1"]["public_ips"] == []
    assert fake.paths() == ["/linode/instances"]


def test_show_instance_unknown_name():
    patcher, fake = _api({("GET", "/linode/instances"): lambda **_: _page([])})
    with patcher, pytest.raises(SaltCloudNotFound):
        linode.show_instance("ghost", call="action")
    assert json.loads(fake.calls[0]["headers"]["X-Filter"]) == {"label": "ghost"}


def test_show_pricing(opts):
    price = {"id": "g6-nanode-1", "price": {"hourly": 0.0075, "monthly": 5.0}}
    patcher, _ = _api({("GET", "/linode/types/g6-nanode-1"): lambda **_: price})
    with patcher:
        ret = linode.show_pricing({"profile": "nano"}, call="function")
    assert ret["nano"]["per_month"] == 5.0
    assert ret["nano"]["per_day"] == pytest.approx(0.18)


# --- lifecycle ----------------------------------------------------------------------


def test_destroy_deletes_by_id_and_returns_truthy(utils):
    """salt-cloud skips removing the minion key when destroy returns a falsy value."""
    patcher, fake = _api(
        {
            ("GET", "/linode/instances"): lambda **_: _page([_instance(42, "web1")]),
            ("DELETE", "/linode/instances/42"): lambda **_: {},
        }
    )
    with patcher:
        assert linode.destroy("web1") == {"Destroyed": "web1 was destroyed."}
    assert fake.paths("DELETE") == ["/linode/instances/42"]
    tags = [c.args[2] for c in utils["cloud.fire_event"].call_args_list]
    assert tags == ["salt/cloud/web1/destroying", "salt/cloud/web1/destroyed"]


def _create_routes(created, booted_instance):
    return {
        ("POST", "/linode/instances"): lambda json, **_: created.update(json)
        or _instance(7, json["label"], status="provisioning", ipv4=()),
        ("GET", "/account/events"): lambda **_: _page(
            [
                {
                    "id": 900,
                    "action": "linode_create",
                    "status": "finished",
                    "entity": {"type": "linode", "id": 7},
                }
            ]
        ),
        ("GET", "/linode/instances/7"): lambda **_: booted_instance,
    }


def test_create_new_linode_bootstraps_on_public_ip(utils):
    created = {}
    vm_ = {
        "name": "web1",
        "profile": None,
        "driver": "my-linode:linode",
        "size": "g6-nanode-1",
        "location": "us-west",
        "image": "linode/ubuntu24.04",
        "ssh_pubkey": "ssh-ed25519 AAAA test",
    }
    patcher, _ = _api(_create_routes(created, _instance(7, "web1")))
    with patcher:
        ret = linode.create(vm_)

    assert created["label"] == "web1"
    assert created["root_pass"] == "F00barbaz"
    assert created["authorized_keys"] == ["ssh-ed25519 AAAA test"]
    assert created["private_ip"] is False
    assert "metadata" not in created
    assert vm_["ssh_host"] == "45.79.10.5"
    assert ret["deployed"] is True and ret["id"] == 7
    utils["cloud.bootstrap"].assert_called_once()


def test_create_private_interface_without_private_ip_fails_clearly():
    vm_ = {
        "name": "web1",
        "profile": None,
        "driver": "my-linode:linode",
        "ssh_interface": "private_ips",
    }
    patcher, _ = _api(_create_routes({}, _instance(7, "web1", ipv4=("45.79.10.5",))))
    with patcher, pytest.raises(SaltCloudSystemExit, match="no private ips"):
        linode.create(vm_)


def test_create_from_clone_sets_label_and_boots():
    source = _instance(3, "golden", status="offline")
    cloned = {}
    routes = {
        ("GET", "/linode/instances"): lambda **_: _page([source]),
        ("POST", "/linode/instances/3/clone"): lambda json, **_: cloned.update(json)
        or _instance(7, json.get("label", "linode7"), status="offline", ipv4=()),
        ("GET", "/account/events"): lambda **_: _page([]),
        ("POST", "/linode/instances/7/boot"): lambda **_: {},
    }
    states = iter(["offline", "running", "running", "running"])
    routes[("GET", "/linode/instances/7")] = lambda **_: _instance(7, "web2", status=next(states))
    vm_ = {"name": "web2", "profile": None, "driver": "my-linode:linode", "clonefrom": "golden"}

    patcher, fake = _api(routes)
    with patcher:
        linode.create(vm_)
    assert cloned == {"region": "us-west", "type": "g6-nanode-1", "label": "web2"}
    assert "/linode/instances/7/boot" in fake.paths("POST")


def test_create_rejects_invalid_label():
    patcher, fake = _api({})
    with patcher:
        assert linode.create({"name": "-bad", "profile": None, "driver": "x"}) is False
    assert not fake.calls


def test_failed_event_raises():
    with pytest.raises(SaltCloudSystemExit, match="failed"):
        linode.LinodeAPI._check_event_status(
            {"status": "failed", "action": "linode_create", "entity": {"type": "linode", "id": 1}},
            "finished",
        )


# --- public function call checks ---------------------------------------------------


@pytest.mark.parametrize(
    "func,kwargs,match",
    [
        (linode.avail_sizes, {"call": "action"}, "avail_sizes function"),
        (linode.reboot, {"name": "x", "call": "function"}, "reboot action"),
        (linode.show_pricing, {"kwargs": {}, "call": "action"}, "show_pricing function"),
        (linode.start, {"name": "x", "call": "function"}, "start action"),
    ],
)
def test_wrong_call_type_messages_name_the_right_function(func, kwargs, match):
    with pytest.raises(SaltCloudException, match=match):
        func(**kwargs)


def test_boot_action_without_kwargs_needs_config_but_does_not_crash():
    patcher, fake = _api(
        {
            ("GET", "/linode/instances"): lambda **_: _page([_instance(5, "web1", "offline")]),
            ("POST", "/linode/instances/5/boot"): lambda **_: {},
            ("GET", "/linode/instances/5"): lambda **_: _instance(5, "web1"),
        }
    )
    with patcher:
        assert linode.boot(name="web1", call="action") is True
    assert fake.paths("POST") == ["/linode/instances/5/boot"]


def test_loader_finds_driver_via_entry_point(tmp_path, opts):
    import salt.config  # pylint: disable=import-outside-toplevel
    import salt.loader  # pylint: disable=import-outside-toplevel

    cloud_opts = salt.config.cloud_config(str(tmp_path / "cloud"))
    cloud_opts.update(
        cachedir=str(tmp_path),
        extension_modules=str(tmp_path / "extmods"),
        providers=opts["providers"],
    )
    funcs = salt.loader.clouds(cloud_opts)
    assert "linode.create" in funcs
    assert "linode.get_plan_id" not in funcs


def test_ssh_key_files_are_read(tmp_path):
    key = tmp_path / "id.pub"
    key.write_text("ssh-ed25519 AAAA file-key\n", encoding="utf-8")
    vm_ = {
        "driver": "my-linode:linode",
        "ssh_key_files": [str(key)],
        "ssh_pubkey": "ssh-ed25519 AAAA inline",
    }
    assert linode._get_ssh_keys(vm_) == ["ssh-ed25519 AAAA file-key", "ssh-ed25519 AAAA inline"]


def test_unreadable_ssh_key_file_says_why(tmp_path):
    """Seen live: salt-cloud ran as user 'salt' and a key under /root was
    reported as 'Invalid SSH key file' instead of a permission problem."""
    missing = tmp_path / "nope.pub"
    with pytest.raises(SaltCloudSystemExit, match=r"Cannot read SSH key file .*nope\.pub"):
        linode._get_ssh_keys({"driver": "my-linode:linode", "ssh_key_files": [str(missing)]})


CLOUD_CONFIG = """#cloud-config
apt:
  security:
    - arches: [default]
      uri: http://mirrors.linode.com/ubuntu
"""


def test_create_sends_userdata_file_as_metadata(tmp_path, utils):
    userdata = tmp_path / "mirror.yml"
    userdata.write_text(CLOUD_CONFIG, encoding="utf-8")
    created = {}
    vm_ = {
        "name": "web1",
        "profile": None,
        "driver": "my-linode:linode",
        "size": "g6-nanode-1",
        "location": "us-west",
        "image": "linode/ubuntu24.04",
        "userdata_file": str(userdata),
    }
    patcher, _ = _api(_create_routes(created, _instance(7, "web1")))
    with patcher:
        linode.create(vm_)
    assert base64.b64decode(created["metadata"]["user_data"]).decode() == CLOUD_CONFIG
    utils["cloud.userdata_template"].assert_called_once()


def test_inline_userdata_is_rendered_with_userdata_template(utils):
    utils["cloud.userdata_template"].side_effect = lambda _opts, _vm, data: data.upper()
    encoded = linode._get_userdata({"driver": "my-linode:linode", "userdata": "#cloud-config\n"})
    assert base64.b64decode(encoded).decode() == "#CLOUD-CONFIG\n"


def test_no_userdata_returns_none(utils):
    assert linode._get_userdata({"driver": "my-linode:linode"}) is None
    utils["cloud.userdata_template"].assert_not_called()


def test_userdata_and_userdata_file_together_are_rejected(tmp_path):
    vm_ = {"driver": "my-linode:linode", "userdata": "x", "userdata_file": str(tmp_path / "y")}
    with pytest.raises(SaltCloudConfigError, match="not both"):
        linode._get_userdata(vm_)


def test_unreadable_userdata_file_says_why(tmp_path):
    vm_ = {"driver": "my-linode:linode", "userdata_file": str(tmp_path / "nope.yml")}
    with pytest.raises(SaltCloudSystemExit, match=r"Cannot read userdata_file .*nope\.yml"):
        linode._get_userdata(vm_)
