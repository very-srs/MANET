"""Exercise host issuance and the first-boot payload without touching a disk."""
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest

PROVISIONING = Path(__file__).resolve().parents[1] / "provisioning"
PASSWORD = b"a disposable test passphrase\n"
PWSH = os.environ.get("MANET_PWSH") or shutil.which("pwsh")
PKI = Path("etc/manet/tak-pki")
PROFILE_FILES = {"mesh-id", "root.pem", "root.p12"}
# Every radio can run the TAK server later. The digest installs it at first boot.
RADIO_FILES = {"mesh-id", "radio-id", "root.pem", "issuer.pem", "issuer.key",
               "ots-host", "ots-server.pem", "ots-server.key"}
OTS_FILES = RADIO_FILES | {"ots-bundle.sha256"}
OTS_OPTIONS = ("--ots-host=tak.mesh.example", "--ots-bundle-hash=" + "A" * 64)


def run(*args, data=None, check=True, **options):
    return subprocess.run(args, input=data, check=check, capture_output=True, **options)


@unittest.skipUnless(shutil.which("openssl"), "OpenSSL is required")
class MeshPkiTests(unittest.TestCase):
    def setUp(self):
        self.scratch = tempfile.TemporaryDirectory()
        self.addCleanup(self.scratch.cleanup)
        self.work = Path(self.scratch.name)
        self.mesh = self.work / "mesh"
        self.mesh.mkdir(mode=0o700)
        self.host("create", self.mesh)

    def host(self, *args, password=PASSWORD, check=True):
        return run(sys.executable, PROVISIONING / "mesh-pki.py", *args, data=password, check=check)

    def firstboot(self, template, name, mesh=None, options=()):
        script = self.work / name
        shutil.copyfile(PROVISIONING / template, script)
        self.host("issue", mesh or self.mesh, script, *options)
        run("bash", "-n", script)
        content = script.read_text()
        block = re.search(r"(?ms)^# >>> MANET EMBEDDED PKI >>>\n.*?^# <<< MANET EMBEDDED PKI <<<\n", content)
        self.assertIsNotNone(block)
        script.write_text("#!/bin/bash\nset -x\n" + block[0].replace(
            "pki_parent=/etc/manet", f'pki_parent="{self.work / name}-root/etc/manet"'
        ) + "echo completed\n")
        script.chmod(0o700)
        return script, self.work / f"{name}-root" / PKI

    def verify(self, directory, root=None):
        root = root or directory / "root.pem"
        issuer = directory / "issuer.pem"
        key = directory / "issuer.key"
        run("openssl", "verify", "-CAfile", root, issuer)
        self.assertEqual(run("openssl", "x509", "-in", issuer, "-noout", "-pubkey").stdout,
                         run("openssl", "pkey", "-in", key, "-pubout").stdout)
        extensions = run("openssl", "x509", "-in", issuer, "-noout", "-text").stdout
        self.assertIn(b"CA:TRUE, pathlen:0", extensions)
        self.assertIn(b"TLS Web Client Authentication", extensions)
        self.assertNotIn(b"TLS Web Server Authentication", extensions)

    def test_mesh_certificate_names_an_organization(self):
        """Android shows the organization, and "null" without one."""
        name = subprocess.run(['openssl', 'x509', '-in', str(self.mesh / 'root.pem'), '-noout',
                               '-subject', '-nameopt', 'RFC2253'],
                              check=True, capture_output=True, text=True).stdout.strip()
        self.assertRegex(name, r'\Asubject=CN=MANET Mesh [0-9a-f]{32},O=MANET\Z')

    def test_two_radios_share_a_root_and_firstboot_clears_staging(self):
        pi, one = self.firstboot("firstrun.sh.template", "pi")
        rock, two = self.firstboot("rock3a-provision.sh.template", "rock")
        pending = pi.read_bytes()
        self.assertNotIn((self.mesh / "root.p12").read_bytes(), pending)
        for script, directory in ((pi, one), (rock, two)):
            outcome = run("bash", script)
            self.assertIn(b"completed", outcome.stdout)
            self.assertNotIn(b"PRIVATE KEY", outcome.stderr)
            self.assertNotIn(b"issuer.key", outcome.stderr)
            self.assertNotIn(b"MANET EMBEDDED PKI", script.read_bytes())
            self.assertEqual((directory / "root.pem").read_bytes(), (self.mesh / "root.pem").read_bytes())
            self.assertEqual((directory / "mesh-id").read_bytes(), (self.mesh / "mesh-id").read_bytes())
            self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE((directory / "issuer.key").stat().st_mode), 0o600)
            self.assertEqual({p.name for p in directory.iterdir()},
                             RADIO_FILES)
            self.verify(directory)
        self.assertNotEqual((one / "radio-id").read_bytes(), (two / "radio-id").read_bytes())
        self.assertNotEqual((one / "issuer.key").read_bytes(), (two / "issuer.key").read_bytes())
        self.assertEqual({path.name for path in self.mesh.iterdir()}, PROFILE_FILES)
        pi.write_bytes(pending)
        run("bash", pi)  # retry after committing files but before clearing the source
        self.assertNotIn(b"MANET EMBEDDED PKI", pi.read_bytes())
        custom = b": <<'CUSTOM'\n# >>> MANET EMBEDDED PKI >>>\n# <<< MANET EMBEDDED PKI <<<\nCUSTOM\n"
        pi.write_bytes(pending + custom)
        run("bash", pi)
        self.assertTrue(pi.read_bytes().endswith(custom))

    def test_wrong_password_and_wrong_mesh_do_not_issue(self):
        script = self.work / "firstboot"
        shutil.copyfile(PROVISIONING / "firstrun.sh.template", script)
        original = script.read_bytes()
        failure = self.host("issue", self.mesh, script, password=b"an entirely wrong password\n",
                            check=False)
        self.assertNotEqual(failure.returncode, 0)
        self.assertEqual(script.read_bytes(), original)
        other = self.work / "other"
        other.mkdir(mode=0o700)
        self.host("create", other)
        self.assertNotEqual((self.mesh / "root.pem").read_bytes(), (other / "root.pem").read_bytes())
        pi, issued = self.firstboot("firstrun.sh.template", "pi")
        run("bash", pi)
        result = run("openssl", "verify", "-CAfile", other / "root.pem", issued / "issuer.pem",
                     check=False)
        self.assertNotEqual(result.returncode, 0)

    def test_linux_menu_creates_then_reopens_the_same_mesh(self):
        full = (PROVISIONING / "linux-flasher.sh").read_text()
        definitions = "\n".join(re.search(fr"(?ms)^{name}\(\) \{{.*?^\}}", full)[0]
                                for name in ("save_config", "load_config", "ask_mesh_ots", "select_mesh_profile"))
        harness = self.work / "menu.sh"
        harness.write_text("""set -e
validate_ssh_username() { return 0; }
ask_questions() {
    MESH_SSID=field-net
    REGULATORY_DOMAIN=US
    HALOW_REGULATORY_DOMAIN=US
    RADIO_USER=radio
}
""" + definitions + """
select_mesh_profile
printf 'selected=%s\n' "$MESH_PROFILE"
printf 'ssid=%s\n' "$MESH_SSID"
printf 'ots=%s\n' "$OTS_HOST"
""")
        profiles = self.work / "local profiles"
        env = dict(os.environ, SCRIPT_DIR=str(PROVISIONING), MESH_PROFILE_DIR=str(profiles),
                   CONFIG_DIR=str(self.work / "legacy"))
        new_answers = b"1\nField Mesh\ny\n" + PASSWORD * 2
        created = run("bash", harness, data=new_answers, env=env)
        folder = profiles / "Field Mesh"
        root = (folder / "root.pem").read_bytes()
        self.assertIn(f"selected={folder}".encode(), created.stdout)
        reopened = run("bash", harness, data=b"2\n1\n" + PASSWORD, env=env)
        self.assertIn(f"selected={folder}".encode(), reopened.stdout)
        self.assertIn(b"ssid=field-net", reopened.stdout)
        self.assertIn(b"ots=tak.mesh.local", reopened.stdout)
        # Profiles saved before 0.589 name a bundle digest.
        settings = folder / "config.conf"
        saved = settings.read_text()
        for old, host in (('OTS_BUNDLE_HASH="' + "a" * 64 + '"', b"ots=tak.mesh.local\n"),
                          ('OTS_BUNDLE_HASH=""', b"ots=\n"), ('INSTALL_OTS="n"', b"ots=\n")):
            settings.write_text(saved.replace('INSTALL_OTS="y"', old))
            self.assertIn(host, run("bash", harness, data=b"2\n1\n" + PASSWORD, env=env).stdout)
        self.assertEqual(root, (folder / "root.pem").read_bytes())
        self.assertNotIn(PASSWORD.strip(), created.stdout + reopened.stdout)

    def test_ots_opt_in_installs_a_root_signed_server_identity(self):
        script, directory = self.firstboot("firstrun.sh.template", "ots", options=OTS_OPTIONS)
        outcome = run("bash", script)
        self.assertNotIn(b"ots-server.key", outcome.stderr)
        self.assertEqual((directory / "ots-bundle.sha256").read_text().strip(), "a" * 64)
        self.assertEqual((directory / "ots-host").read_text().strip(), "tak.mesh.example")
        leaf = directory / "ots-server.pem"
        root = directory / "root.pem"
        run("openssl", "verify", "-CAfile", root, "-purpose", "sslserver",
            "-verify_hostname", "tak.mesh.example", leaf)
        self.assertNotEqual(run("openssl", "verify", "-CAfile", root, "-purpose", "sslclient",
                                leaf, check=False).returncode, 0)
        self.assertEqual(stat.S_IMODE((directory / "ots-server.key").stat().st_mode), 0o600)
        other_script, other = self.firstboot("rock3a-provision.sh.template", "ots-second", options=OTS_OPTIONS)
        run("bash", other_script)
        run("openssl", "verify", "-CAfile", root, "-purpose", "sslserver",
            "-verify_hostname", "tak.mesh.example", other / "ots-server.pem")
        self.assertNotEqual((directory / "ots-server.key").read_bytes(),
                            (other / "ots-server.key").read_bytes())
        for radio in (directory, other):
            self.verify(radio, root)
            self.assertEqual({path.name for path in radio.iterdir()}, OTS_FILES)
        self.assertEqual({path.name for path in self.mesh.iterdir()}, PROFILE_FILES)

    def test_firstboot_refuses_an_incomplete_ots_payload(self):
        script, directory = self.firstboot("firstrun.sh.template", "partial", options=OTS_OPTIONS)
        script.write_text(re.sub(r"(?m)^ots-server\.key .*\n", "", script.read_text()))
        result = run("bash", script, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(directory.exists())

    def test_intermediate_can_issue_for_client_authentication_only(self):
        script, directory = self.firstboot("firstrun.sh.template", "purpose")
        run("bash", script)
        request = self.work / "leaf.csr"
        leaf = self.work / "leaf.pem"
        extensions = self.work / "leaf.ext"
        extensions.write_text("basicConstraints=critical,CA:FALSE\n"
                              "keyUsage=critical,digitalSignature\n"
                              "extendedKeyUsage=clientAuth,serverAuth\n")
        run("openssl", "req", "-new", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=test",
            "-keyout", self.work / "leaf.key", "-out", request)
        run("openssl", "x509", "-req", "-in", request, "-out", leaf,
            "-CA", directory / "issuer.pem", "-CAkey", directory / "issuer.key",
            "-set_serial", "1", "-days", "1", "-extfile", extensions)
        args = ("openssl", "verify", "-CAfile", directory / "root.pem",
                "-untrusted", directory / "issuer.pem", "-purpose")
        run(*args, "sslclient", leaf)
        self.assertNotEqual(run(*args, "sslserver", leaf, check=False).returncode, 0)

    @unittest.skipUnless(PWSH, "PowerShell is required")
    def test_windows_and_linux_can_issue_from_each_others_profile(self):
        windows = self.work / "windows"
        windows.mkdir(mode=0o700)
        script = self.work / "cross.ps1"
        script.write_text("""
$ErrorActionPreference = 'Stop'
. $env:PKI_WINDOWS
$password = ConvertTo-SecureString ([Console]::ReadLine()) -AsPlainText -Force
New-MeshRoot -Directory $env:WINDOWS_PROFILE -Password $password
$radio = New-MeshRadioFiles -Directory $env:LINUX_PROFILE -Password $password -OtsHost 'tak.mesh.example' -BundleHash ('a' * 64)
foreach ($name in $radio.Keys) {
    [IO.File]::WriteAllText((Join-Path $env:ISSUED $name), $radio[$name])
}
""")
        from_linux = self.work / "windows-issued"
        from_linux.mkdir()
        run(PWSH, "-NoProfile", "-File", script, data=PASSWORD,
            env=dict(os.environ, PKI_WINDOWS=str(PROVISIONING / "mesh-pki.ps1"),
                     WINDOWS_PROFILE=str(windows), LINUX_PROFILE=str(self.mesh),
                     ISSUED=str(from_linux)))
        self.verify(from_linux, self.mesh / "root.pem")
        self.assertEqual({path.name for path in from_linux.iterdir()}, OTS_FILES)
        run("openssl", "verify", "-CAfile", self.mesh / "root.pem", "-purpose", "sslserver",
            "-verify_hostname", "tak.mesh.example", from_linux / "ots-server.pem")
        # Nothing renews this certificate, so a year would be too short.
        run("openssl", "x509", "-in", from_linux / "ots-server.pem", "-noout", "-checkend", str(800 * 86400))
        pfx = (windows / "root.p12").read_bytes()
        rock, from_windows = self.firstboot("rock3a-provision.sh.template", "cross", mesh=windows,
                                           options=OTS_OPTIONS)
        run("bash", rock)
        self.verify(from_windows, windows / "root.pem")
        run("openssl", "verify", "-CAfile", windows / "root.pem", "-purpose", "sslserver",
            "-verify_hostname", "tak.mesh.example", from_windows / "ots-server.pem")
        # Nothing renews this certificate, so a year would be too short.
        run("openssl", "x509", "-in", from_windows / "ots-server.pem", "-noout", "-checkend", str(800 * 86400))
        self.assertEqual({path.name for path in from_windows.iterdir()}, OTS_FILES)
        for profile in (self.mesh, windows):
            self.assertEqual({path.name for path in profile.iterdir()}, PROFILE_FILES)
        self.assertEqual((windows / "root.p12").read_bytes(), pfx)
