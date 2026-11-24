"""rc-file credentials (DESIGN-V2 §12)."""

import os
import shutil
import subprocess

import pytest

from neutron_migrate import display, rc
from neutron_migrate.errors import UsageError

_FAKE_PW = "Kolla p@ss$word"  # fake test value with shell metacharacters
_PW_LINE = "export OS_PASSWORD=" + "'" + _FAKE_PW + "'"

KOLLA_RC = """# Ansible managed
export OS_PROJECT_DOMAIN_NAME='Default'
export OS_USER_DOMAIN_NAME='Default'
export OS_PROJECT_NAME='admin'
export OS_TENANT_NAME='admin'
export OS_USERNAME='admin'
@@PW_LINE@@
export OS_AUTH_URL='http://192.0.2.10:5000'
export OS_INTERFACE='internal'
export OS_ENDPOINT_TYPE='internalURL'
export OS_IDENTITY_API_VERSION='3'
export OS_REGION_NAME='RegionOne'
export OS_AUTH_PLUGIN='password'
export MULTILINE_NOT_OS='a
b'
LOCAL_ONLY=1
""".replace("@@PW_LINE@@", _PW_LINE)

PROMPT_RC = KOLLA_RC.replace(
    _PW_LINE,
    "read -sr OS_PASSWORD_INPUT\nexport OS_PASSWORD=$OS_PASSWORD_INPUT")


def _bash_candidates():
    env = os.environ.get("NEUTRON_MIGRATE_TEST_BASH")
    if env:
        yield env
    found = shutil.which("bash")
    if found and "system32" not in found.lower() and "windowsapps" not in found.lower():
        yield found
    for p in (r"C:\Program Files\Git\bin\bash.exe", r"C:\Program Files\Git\usr\bin\bash.exe", "/bin/bash"):
        if os.path.exists(p):
            yield p


def real_bash(tmp_path):
    probe = tmp_path / "probe.sh"
    probe.write_text("export OS_PROBE=1\n")
    for b in _bash_candidates():
        try:
            r = subprocess.run([b, "-c", 'set -a; source "$1"; env -0', "_", str(probe)], capture_output=True,
                               timeout=15, stdin=subprocess.DEVNULL)
        except (OSError, subprocess.TimeoutExpired):
            continue
        if b"OS_PROBE=1" in r.stdout:
            return b
    pytest.skip("no working bash found")


def write(tmp_path, text, name="admin-openrc.sh"):
    p = tmp_path / name
    p.write_text(text, newline="\n")
    return str(p)


def test_rc_load_kolla_openrc(tmp_path):
    bash = real_bash(tmp_path)
    path = write(tmp_path, KOLLA_RC)
    c = rc.load_rc(path, environ={"PATH": os.environ.get("PATH", "")}, bash=bash)
    assert c.auth_url == "http://192.0.2.10:5000"
    assert c.values["OS_PASSWORD"] == _FAKE_PW
    assert c.values["OS_INTERFACE"] == "internal"
    assert c.prompts is False
    kw = rc.connect_kwargs(c)
    assert kw["auth"]["project_name"] == "admin" and kw["auth"]["user_domain_name"] == "Default"
    assert kw["interface"] == "internal" and kw["region_name"] == "RegionOne" and kw["auth_type"] == "password"


def test_rc_filters_non_os_vars(tmp_path):
    bash = real_bash(tmp_path)
    path = write(tmp_path, KOLLA_RC)
    c = rc.load_rc(path, environ={"PATH": os.environ.get("PATH", ""), "OS_EXTRA_FROM_SHELL": "leak",
                                  "SECRET_TOKEN": "x"}, bash=bash)
    assert all(k.startswith("OS_") for k in c.values)
    assert "MULTILINE_NOT_OS" not in c.values and "LOCAL_ONLY" not in c.values
    assert "OS_EXTRA_FROM_SHELL" not in c.values  # child env is scrubbed (only PATH/HOME/LANG/OS_PASSWORD)


def test_rc_prompting_file_without_tty_exits_2(tmp_path):
    bash = real_bash(tmp_path)
    path = write(tmp_path, PROMPT_RC)
    with pytest.raises(UsageError) as ei:
        rc.load_rc(path, environ={"PATH": os.environ.get("PATH", "")}, isatty=lambda: False, bash=bash)
    assert ei.value.exit_code == 2
    assert "prompts for password; export OS_PASSWORD" in str(ei.value)
    # an exported OS_PASSWORD satisfies it
    c = rc.load_rc(path, environ={"PATH": os.environ.get("PATH", ""), "OS_PASSWORD": "from-env"},
                   isatty=lambda: False, bash=bash)
    assert c.values["OS_PASSWORD"] == "from-env"


def test_rc_prompting_file_with_tty_uses_getpass(tmp_path):
    bash = real_bash(tmp_path)
    path = write(tmp_path, PROMPT_RC)
    prompts = []

    def fake_getpass(prompt):
        prompts.append(prompt)
        return "typed-secret"

    c = rc.load_rc(path, environ={"PATH": os.environ.get("PATH", "")}, isatty=lambda: True, getpass=fake_getpass,
                   bash=bash)
    assert c.values["OS_PASSWORD"] == "typed-secret"
    assert prompts == [f"OS_PASSWORD for {path}: "]
    assert display.redact("error typed-secret") == "error ***"


def test_rc_missing_required_var_exits_2(tmp_path):
    bash = real_bash(tmp_path)
    path = write(tmp_path, KOLLA_RC.replace("export OS_USER_DOMAIN_NAME='Default'\n", ""))
    with pytest.raises(UsageError) as ei:
        rc.load_rc(path, environ={"PATH": os.environ.get("PATH", "")}, bash=bash)
    assert ei.value.exit_code == 2 and "OS_USER_DOMAIN_NAME|OS_USER_DOMAIN_ID" in str(ei.value)
    with pytest.raises(UsageError):
        rc.load_rc(str(tmp_path / "nope.sh"))
    with pytest.raises(UsageError):
        rc.load_rc(str(tmp_path))  # a directory
    big = write(tmp_path, "#" * (rc.MAX_RC_SIZE + 1), name="big.sh")
    with pytest.raises(UsageError):
        rc.load_rc(big)


def test_rc_env_fallback_when_no_flag():
    env = {"OS_AUTH_URL": "https://k:5000/v3", "OS_USERNAME": "u", "OS_PASSWORD": "pw-env-123",
           "OS_PROJECT_ID": "pid", "OS_USER_DOMAIN_ID": "default", "OS_PROJECT_DOMAIN_ID": "default",
           "HOME": "/root", "PATH": "/bin"}
    c = rc.creds_from_env(env)
    assert c.source == "environment" and set(c.values) == {k for k in env if k.startswith("OS_")}
    with pytest.raises(UsageError):
        rc.creds_from_env({"OS_AUTH_URL": "x"})
    # app credential and token variants
    assert rc.creds_from_env({"OS_AUTH_URL": "x", "OS_APPLICATION_CREDENTIAL_ID": "i",
                              "OS_APPLICATION_CREDENTIAL_SECRET": "s"}).values
    assert rc.creds_from_env({"OS_AUTH_URL": "x", "OS_TOKEN": "t", "OS_PROJECT_ID": "p",
                              "OS_PROJECT_DOMAIN_ID": "default"}).values


def test_rc_repr_redacts_password():
    c = rc.creds_from_env({"OS_AUTH_URL": "x", "OS_USERNAME": "u", "OS_PASSWORD": "Sup3r-Secret",
                           "OS_PROJECT_NAME": "p", "OS_USER_DOMAIN_NAME": "d", "OS_PROJECT_DOMAIN_NAME": "d"})
    assert "Sup3r-Secret" not in repr(c) and "Sup3r-Secret" not in str(c)
    assert "***" in repr(c)
    assert "Sup3r-Secret" not in str(c.public_info())
    assert display.redact("Unauthorized for Sup3r-Secret") == "Unauthorized for ***"


def test_connect_called_with_explicit_auth_no_yaml_no_env(monkeypatch):
    c = rc.creds_from_env({"OS_AUTH_URL": "https://good:5000/v3", "OS_USERNAME": "admin", "OS_PASSWORD": "pw",
                           "OS_PROJECT_NAME": "admin", "OS_USER_DOMAIN_NAME": "Default",
                           "OS_PROJECT_DOMAIN_NAME": "Default", "OS_REGION_NAME": "R1",
                           "OS_ENDPOINT_TYPE": "internalURL", "OS_CACERT": "/etc/ca.pem", "OS_INSECURE": "false"})
    captured = {}
    rc.connect(c, connect_fn=lambda **kw: captured.update(kw) or "conn")
    assert captured["load_yaml_config"] is False and captured["load_envvars"] is False
    assert captured["auth_type"] == "password"
    assert captured["auth"] == {"auth_url": "https://good:5000/v3", "username": "admin", "password": "pw",
                                "project_name": "admin", "user_domain_name": "Default",
                                "project_domain_name": "Default"}
    assert captured["region_name"] == "R1" and captured["interface"] == "internal"
    assert captured["cacert"] == "/etc/ca.pem" and captured["verify"] is True
    # with the real SDK loader: environment OS_* and clouds.yaml are ignored
    import openstack.config

    monkeypatch.setenv("OS_AUTH_URL", "https://evil:5000/v3")
    monkeypatch.setenv("OS_CLOUD", "evil")
    kw = rc.connect_kwargs(c)
    region = openstack.config.get_cloud_region(**kw)
    assert region.config["auth"]["auth_url"] == "https://good:5000/v3"
    assert region.region_name == "R1"


def test_rc_bash_error_includes_redacted_stderr(tmp_path):
    bash = real_bash(tmp_path)
    path = write(tmp_path, "export OS_AUTH_URL=http://x\necho \"cannot reach vault for pw-from-env-77\" >&2\nexit 4\n")
    with pytest.raises(UsageError) as ei:
        rc.load_rc(path, environ={"PATH": os.environ.get("PATH", ""), "OS_PASSWORD": "pw-from-env-77"}, bash=bash)
    msg = str(ei.value)
    assert ei.value.exit_code == 2
    assert "bash exited 4" in msg and "cannot reach vault for ***" in msg and "pw-from-env-77" not in msg
    empty = write(tmp_path, "echo only-stderr >&2\n", name="empty.sh")
    with pytest.raises(UsageError) as ei:
        rc.load_rc(empty, environ={"PATH": os.environ.get("PATH", "")}, bash=bash)
    assert "exported no OS_* variables; bash stderr: only-stderr" in str(ei.value)


def test_rc_prompting_file_tty_eof_exits_2(tmp_path):
    """Lab BUG-DM3: getpass hits EOF (pty closed) -> clear exit 2, no EOFError traceback."""
    bash = real_bash(tmp_path)
    path = write(tmp_path, PROMPT_RC)

    def eof(prompt):
        raise EOFError()

    with pytest.raises(UsageError) as ei:
        rc.load_rc(path, environ={"PATH": os.environ.get("PATH", "")}, isatty=lambda: True, getpass=eof, bash=bash)
    assert ei.value.exit_code == 2 and "none could be read from the terminal (EOF); export OS_PASSWORD" in str(ei.value)
    with pytest.raises(UsageError):
        rc.load_rc(path, environ={"PATH": os.environ.get("PATH", "")}, isatty=lambda: True, getpass=lambda p: "",
                   bash=bash)


def test_rc_prompt_eof_through_cli_exit_2(h, capsys, monkeypatch):
    """Same through the CLI with the real rc loader (Runtime.load_rc default)."""
    from neutron_migrate.runtime import _default_load_rc

    bash = real_bash(h.tmp)
    path = write(h.tmp, PROMPT_RC)
    h.rt.load_rc = _default_load_rc
    h.rt.bash = bash
    h.rt.environ = {"PATH": os.environ.get("PATH", "")}
    h.rt.isatty = lambda: True

    def eof(prompt):
        raise EOFError()

    h.rt.getpass = eof
    assert h.run("dhcp-move", "--src-rc", path, "--network", "x", "--dry-run") == 2
    cap = capsys.readouterr()
    assert "export OS_PASSWORD" in cap.out and cap.err == ""
