"""Execute page renderers with hostile metadata and inspect their HTML output."""

import ctypes
import ctypes.util
from html.parser import HTMLParser
import importlib.util
import json
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch

import manet_manage as manage
from manet_recovery_status import RECOVERY_JS
from manet_registry import parse_registry

TOOLS = Path(__file__).parent
SPEC = importlib.util.spec_from_file_location('render_status', TOOLS / 'mesh-status.py')
status = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(status)
PAYLOAD = "Test's radio \"'><img src=x onerror=alert(1)> & ');alert(2);//"


class Markup(HTMLParser):
    def __init__(self, markup):
        super().__init__(convert_charrefs=True)
        self.tags, self.attributes, self.text = [], [], []
        self.feed(markup)

    def handle_starttag(self, tag, attrs):
        self.tags.append(tag)
        self.attributes.extend(attrs)

    def handle_data(self, text):
        self.text.append(text)


class JavaScript:
    """Use the system WebKit JavaScript engine without a network or browser."""
    def __init__(self):
        library = ctypes.util.find_library('javascriptcoregtk-4.1') or ctypes.util.find_library('javascriptcoregtk-4.0')
        if not library:
            raise unittest.SkipTest('WebKit JavaScriptCore is not installed')
        self.lib = ctypes.CDLL(library)
        pointer = ctypes.c_void_p
        for name, result, args in (
                ('JSGlobalContextCreate', pointer, [pointer]),
                ('JSGlobalContextRelease', None, [pointer]),
                ('JSStringCreateWithUTF8CString', pointer, [ctypes.c_char_p]),
                ('JSStringRelease', None, [pointer]),
                ('JSStringGetMaximumUTF8CStringSize', ctypes.c_size_t, [pointer]),
                ('JSStringGetUTF8CString', ctypes.c_size_t, [pointer, pointer, ctypes.c_size_t]),
                ('JSEvaluateScript', pointer, [pointer, pointer, pointer, pointer, ctypes.c_int, ctypes.POINTER(pointer)]),
                ('JSValueToStringCopy', pointer, [pointer, pointer, ctypes.POINTER(pointer)])):
            fn = getattr(self.lib, name)
            fn.restype, fn.argtypes = result, args
        self.context = self.lib.JSGlobalContextCreate(None)

    def close(self):
        self.lib.JSGlobalContextRelease(self.context)

    def evaluate(self, source):
        string = self.lib.JSStringCreateWithUTF8CString(source.encode())
        error = ctypes.c_void_p()
        try:
            result = self.lib.JSEvaluateScript(self.context, string, None, None, 1, ctypes.byref(error))
        finally:
            self.lib.JSStringRelease(string)
        value = self.lib.JSValueToStringCopy(self.context, error.value or result, None)
        try:
            size = self.lib.JSStringGetMaximumUTF8CStringSize(value)
            output = ctypes.create_string_buffer(size)
            self.lib.JSStringGetUTF8CString(value, output, size)
            text = output.value.decode()
        finally:
            self.lib.JSStringRelease(value)
        if error.value:
            raise AssertionError(text)
        return text


class RenderingTests(unittest.TestCase):
    def setUp(self):
        self.js = JavaScript()
        self.addCleanup(self.js.close)
        self.js.evaluate(RECOVERY_JS + '''
const elements = {};
const document = {
  getElementById: id => elements[id] || (elements[id] = {
    innerHTML: '', style: {}, appendChild: child => elements[id].innerHTML += child.innerHTML
  }),
  createElement: () => ({innerHTML: ''})
};
let _topo, DATA = null, LOCAL_DETAIL_HTML = '';
let EXPANDED_NODE_IDS = new Set(), PEER_LOADING_IDS = new Set(), PEER_DETAIL_CACHE = {};
const LINK_GREAT_MBPS = 30, LINK_OK_MBPS = 15, LINK_WARN_MBPS = 5, LINK_FULL_SCALE_MBPS = 50;
''')
        for source in (manage.JS, manage.CONFIG_TAB_JS, manage.VOICE_TAB_JS,
                       status.STATUS_HTML.split('<script>', 1)[1].split('</script>', 1)[0].replace('__RECOVERY_JS__', RECOVERY_JS).replace('__REFRESH__', '15000')):
            # Compile the complete script too, catching errors outside the tested renderers.
            self.js.evaluate('new Function(' + json.dumps(source) + '); "ok"')

    def functions(self, source, *names):
        for name in names:
            found = re.search(r'^(?:async )?function ' + name + r'\(.*?^}', source, re.M | re.S)
            self.assertIsNotNone(found, name)
            self.js.evaluate(found[0])

    def safe(self, markup):
        parsed = Markup(markup)
        self.assertNotIn('img', parsed.tags)
        self.assertNotIn('script', parsed.tags)
        self.assertNotIn('svg', parsed.tags)
        for key, value in parsed.attributes:
            self.assertFalse(key.startswith('on'), key)
        self.assertIn(PAYLOAD, ''.join(parsed.text) + ''.join(value or '' for _, value in parsed.attributes))
        return parsed

    def test_topology_radio_pairs_and_progress_keep_metadata_as_text(self):
        self.functions(manage.JS, 'renderTopology', 'buildIfaceControl', 'updatePairs',
                       'normalizeDbm', 'txPowerOptions', 'renderTxPowerSelect', 'isHalowIface',
                       'renderHalowPower', 'renderMeasureStats', 'fmtSecs', 'lastResultText',
                       'sessionMetric', 'metricText')
        node = dict(id=PAYLOAD, hostname=PAYLOAD, ip=PAYLOAD, battery=PAYLOAD,
                    is_me=True, is_gateway=True, gateway_iface=PAYLOAD,
                    interfaces={'wlan0': dict(active=True, channel=PAYLOAD, tx_mcs=PAYLOAD, rx_mcs=PAYLOAD)})
        peer = dict(node, is_me=False, id='peer')
        node['ip'] = '10.0.0.1'
        self.js.evaluate('_topo = ' + json.dumps({'nodes': [node, peer], 'my_ip': '10.0.0.1', 'my_hostname': PAYLOAD}) + '; renderTopology(); buildIfaceControl(); updatePairs();')
        for element in ('node-grid', 'iface-cards', 'pairs-grid'):
            parsed = self.safe(self.js.evaluate(f'elements[{json.dumps(element)}].innerHTML'))
            if element == 'pairs-grid':
                self.assertEqual(parsed.tags.count('input'), 1)
                self.assertIn(('data-src-name', PAYLOAD), parsed.attributes)
        data = dict(done=1, total=2, current=dict(src=PAYLOAD, dst=PAYLOAD),
                    last_result=dict(src=PAYLOAD, dst=PAYLOAD, error=PAYLOAD))
        self.js.evaluate('renderMeasureStats(' + json.dumps(data) + ')')
        self.safe(self.js.evaluate('elements["progress-stats"].innerHTML'))
        self.safe(self.js.evaluate('sessionMetric("TCP", ' + json.dumps({'avg': PAYLOAD, 'min': PAYLOAD, 'max': PAYLOAD}) + ', " Mbps")'))

    def test_status_local_peer_cached_details_atak_and_recovery_escape(self):
        self.functions(status.STATUS_HTML, 'renderNodeList', 'renderLocalPanel', 'renderPeerDrawer',
                       'battColor', 'atakPanel', 'linkClass', 'linkLabel', 'fmtMbps', 'linkPct', 'linkColor', 'fmtAge')
        iface = dict(name=PAYLOAD, role=PAYLOAD, health=PAYLOAD, state=PAYLOAD,
                     addrs=[PAYLOAD], tx_mcs=PAYLOAD, rx_mcs=PAYLOAD, detail=PAYLOAD, faults=[PAYLOAD])
        data = dict(hostname=PAYLOAD, ip=PAYLOAD, uptime=PAYLOAD, version=PAYLOAD, eud_mode=PAYLOAD,
                    ap_ssid=PAYLOAD, interfaces=[iface], euds=[dict(hostname=PAYLOAD, ip=PAYLOAD, mac=PAYLOAD)],
                    gps=dict(available=True, lat=PAYLOAD, lon=PAYLOAD, alt=PAYLOAD),
                    battery=dict(percentage=PAYLOAD, voltage_v=3.7, current_ma=PAYLOAD, power_w=PAYLOAD),
                    recovery=dict(summary=PAYLOAD, details=[dict(label=PAYLOAD, value=PAYLOAD)]),
                    atak=dict(enabled=True, position=dict(lat=PAYLOAD, lon=PAYLOAD, source=PAYLOAD),
                              phones=[dict(callsign=PAYLOAD, uid=PAYLOAD)], manual=dict(uid=PAYLOAD, id=PAYLOAD)))
        self.js.evaluate('const detail = ' + json.dumps(data))
        self.safe(self.js.evaluate('renderLocalPanel(detail)'))
        self.safe(self.js.evaluate('renderPeerDrawer(detail)'))
        node = dict(id='peer', hostname=PAYLOAD, ip=PAYLOAD, mac=PAYLOAD, state='ACTIVE',
                    uptime=PAYLOAD, cpu=PAYLOAD, battery=dict(percentage=PAYLOAD),
                    best_link=dict(iface=PAYLOAD, nexthop=PAYLOAD, mbps=3))
        self.js.evaluate('EXPANDED_NODE_IDS.add("peer"); PEER_DETAIL_CACHE.peer = renderPeerDrawer(detail); renderNodeList([' + json.dumps(node) + ']);')
        self.safe(self.js.evaluate('elements["node-list"].innerHTML'))

    def test_device_names_render_as_text_and_clear_without_hiding_host(self):
        """Radio Device Names are escaped in public and management node rows."""
        self.functions(status.STATUS_HTML, 'renderNodeList', 'battColor',
                       'linkClass', 'linkLabel', 'fmtMbps', 'linkPct',
                       'linkColor', 'fmtAge')
        self.functions(manage.JS, 'renderTopology')
        for name in (PAYLOAD, ''):
            node = dict(id='peer', hostname='mesh-abcd', device_name=name,
                        ip='10.30.0.1', state='ACTIVE', is_me=False)
            self.js.evaluate('DATA = ' + json.dumps({'nodes': [node]}) +
                             '; _topo = DATA; renderNodeList(DATA.nodes);'
                             'renderTopology();')
            for element in ('node-list', 'node-grid'):
                markup = self.js.evaluate(
                    f'elements[{json.dumps(element)}].innerHTML')
                self.assertIn('mesh-abcd', markup)
                if name:
                    self.safe(markup)
                    self.assertIn('Radio Device Name:', markup)
                else:
                    self.assertNotIn('Radio Device Name:', markup)

    def package_page(self, response):
        """Run the package script against a fake fetch that returns response."""
        self.functions(status.STATUS_HTML, 'generateAtakPackage')
        self.js.evaluate("""
const sent = [], clicked = [], revoked = [];
elements['atak-callsign'] = {value: ' Red-1 ', disabled: false};
elements['atak-package-generate'] = {disabled: false};
elements['atak-package-message'] = {textContent: '', dataset: {}};
document.body = {appendChild: () => {}};
document.createElement = () => ({click() { clicked.push(this.download); }, remove() {}});
var AbortSignal = {timeout: () => null};
var URL = {createObjectURL: blob => 'blob:' + blob, revokeObjectURL: url => revoked.push(url)};
var setTimeout = callback => callback();
var fetch = async (url, options) => { sent.push([url, options.method, options.body]); return RESPONSE; };
""".replace('RESPONSE', response))
        self.js.evaluate('generateAtakPackage({preventDefault() {}}); "started"')
        return lambda expression: json.loads(self.js.evaluate(f'JSON.stringify({expression})'))

    def test_the_package_button_downloads_the_zip_the_radio_names(self):
        result = self.package_page("""{ok: true, status: 200,
            headers: {get: name => name === 'Content-Disposition' ? 'attachment; filename="Red-1-ATAK.zip"' : null},
            blob: async () => 'zip'}""")
        self.assertEqual(result('sent'), [['/api/atak/package', 'POST', '{"callsign":"Red-1"}']])
        self.assertEqual(result('clicked'), ['Red-1-ATAK.zip'])
        self.assertEqual(result('revoked'), ['blob:zip'])
        self.assertIn('Downloaded Red-1-ATAK.zip', result('elements["atak-package-message"].textContent'))
        self.assertEqual(result('[elements["atak-callsign"].disabled, elements["atak-package-generate"].disabled]'),
                         [False, False])

    def test_the_package_button_shows_the_radio_refusal(self):
        result = self.package_page("""{ok: false, status: 400,
            json: async () => ({error: 'The callsign administrator is reserved'})}""")
        self.assertEqual(result('clicked'), [])
        self.assertEqual(result('elements["atak-package-message"].textContent'), 'The callsign administrator is reserved')
        self.assertEqual(result('elements["atak-package-message"].dataset.error'), 'true')

    def ots_page(self):
        self.functions(manage.CONFIG_TAB_JS, 'startConfigPolling', 'stopConfigPolling', 'refreshOtsStatus',
                       'renderOtsInstall', 'renderOtsHostStatus', 'updateOtsElapsed')
        self.js.evaluate(re.search(r'^const POLL_MS = \d+;', manage.CONFIG_TAB_JS, re.M)[0])
        self.js.evaluate('''
let now = 1000, timers = {}, statusRequests = 0, marker = false, info;
let pollTimer = null, otsElapsedTimer = null, otsElapsed = null;
let otsBusy = false, otsReading = false, otsRevision = 0, otsPending = null;
const performance = {now: () => now};
const setInterval = (callback, delay) => { timers[delay] = callback; return delay; };
const clearInterval = id => { delete timers[id]; };
document.getElementById('ots-host-status').classList = {toggle: (_name, enabled) => { marker = enabled; }};
function refreshStatus() {}
function showOtsMigration() {}
function U(path) { return '/manage' + path; }
async function manageFetch() { statusRequests++; return {ok: true, json: async () => info}; }
function hostText() {
  return ['state', 'elapsed', 'detail'].map(part => elements['ots-host-' + part].textContent).join('');
}
''')
        return self.js.evaluate

    def test_ots_transition_timer_ticks_locally_and_stops_with_the_config_tab(self):
        page = self.ots_page()
        page('info = {installed: true, state: "activating", elapsed_seconds: 105.5, '
             'parts: {ready: ["database", "message queue"], waiting: ["OpenTAKServer", "web page"]}}; startConfigPolling()')
        self.assertIn('Starting on this radio, 1:45 so far. The first start takes about 3 minutes. '
                      'Ready: database, message queue. Waiting: OpenTAKServer, web page.', page('hostText()'))
        self.assertEqual(page('marker'), 'true')
        self.assertIn('1:46 so far', page('now += 1000; timers[1000](); hostText()'))
        self.assertEqual(page('statusRequests'), '1')
        page('info = {installed: true, state: "deactivating", elapsed_seconds: 12}; timers[5000]()')
        self.assertTrue(page('hostText()').endswith('Stopping on this radio, 0:12 so far.'))
        self.assertEqual(page('marker'), 'true')
        self.assertEqual(page('elements["btn-ots-stop"].disabled'), 'true')
        self.assertEqual(page('stopConfigPolling(); Object.keys(timers).length'), '0')

    def test_ots_install_and_update_are_offered_only_when_they_can_work(self):
        page = self.ots_page()

        def show(**info):
            page('info = ' + json.dumps(info) + '; refreshOtsStatus()')
            button = 'elements["btn-ots-install"]'
            return (page(button + '.hidden') == 'false' and page(button + '.textContent'),
                    page('elements["ots-install-note"].textContent'),
                    page('elements["ots-always-row"].hidden') == 'false')
        button, note, always = show(installed=False, certified=True)
        self.assertEqual((button, always), ('Install OpenTAKServer', False))
        self.assertIn('540 MB', note)
        button, note, _ = show(installed=False, certified=False)
        self.assertFalse(button)
        self.assertIn('Flash it again', note)
        button, note, _ = show(installed=False, certified=True,
                               install={'running': True, 'step': 'Downloading', 'percent': 42})
        self.assertFalse(button)
        self.assertTrue(note.startswith('Downloading (42%).'))
        button, note, _ = show(installed=False, certified=True, install={'running': False, 'error': 'No space left'})
        self.assertEqual((button, note), ('Install OpenTAKServer', 'The last attempt failed. No space left'))
        self.assertEqual(show(installed=True, state='active', version='1.8.4-p4', update=''), (False, '', True))
        button, note, always = show(installed=True, state='active', version='1.8.4-p4', update='1.8.5-p1')
        self.assertEqual((button, always), ('Update OpenTAKServer', True))
        self.assertIn('Version 1.8.5-p1 is available. This radio has 1.8.4-p4.', note)

    def test_ots_failure_and_docker_unavailability_clear_old_progress_details(self):
        page = self.ots_page()
        page('info = {installed: true, state: "activating", elapsed_seconds: 1, '
             'parts: {ready: ["database"], waiting: ["OpenTAKServer"]}}; refreshOtsStatus()')
        self.assertIn('Ready: database.', page('hostText()'))
        page('delete info.parts; info.elapsed_seconds = 8; refreshOtsStatus()')
        self.assertTrue(page('hostText()').endswith('Starting on this radio, 0:08 so far. '
                                                 'The first start takes about 3 minutes.'))
        page('info = {installed: true, state: "failed", parts: {waiting: ["OpenTAKServer"]}}; refreshOtsStatus()')
        self.assertTrue(page('hostText()').endswith('OpenTAKServer could not start. Not ready: OpenTAKServer. '
                                                 'See journalctl -u manet-ots.'))
        self.assertEqual(page('marker'), 'false')
        page('delete info.parts; refreshOtsStatus()')
        self.assertTrue(page('hostText()').endswith('OpenTAKServer could not start. See journalctl -u manet-ots.'))

    def test_ots_pending_grace_period_yields_to_systemd_progress(self):
        page = self.ots_page()
        page('otsPending = {enabled: true, until: now + 10000}; '
             'info = {installed: true, state: "inactive"}; refreshOtsStatus()')
        self.assertTrue(page('hostText()').endswith('Starting on this radio. The first start takes about 3 minutes.'))
        self.assertEqual(page('marker'), 'true')
        self.assertEqual(page('elements["btn-ots-start"].disabled'), 'true')
        page('info.state = "activating"; info.elapsed_seconds = 0; refreshOtsStatus()')
        self.assertIn('Starting on this radio, 0:00 so far.', page('hostText()'))
        self.assertEqual(page('otsPending'), 'null')

    def test_ack_table_and_saved_sessions_escape_names_and_attributes(self):
        self.functions(manage.CONFIG_TAB_JS, 'renderStatus')
        self.js.evaluate('let formPopulated = true, STATUS = null; renderStatus(' + json.dumps({
            'nodes': [dict(hostname=PAYLOAD, ip=PAYLOAD)]}) + ')')
        self.safe(self.js.evaluate('elements["ack-tbody"].innerHTML'))
        self.functions(manage.JS, 'loadSessions', 'sessionMetric', 'metricText')
        self.js.evaluate('''
function U(path) { return '/manage' + path; }
let sessionsBusy = false;
const sessionData = ''' + json.dumps([{'label': PAYLOAD, 'tests': 1}]) + ''';
async function manageFetch() { return {ok: true, json: async () => sessionData}; }
loadSessions();
''')
        self.safe(self.js.evaluate('elements["sessions-list"].innerHTML'))

    def test_eud_form_edits_base_and_displays_full_broadcast_name_as_text(self):
        parsed = Markup(manage.CONFIG_TAB_HTML)
        self.assertIn(('id', 'f-lan-ap-ssid'), parsed.attributes)
        self.assertRegex(manage.CONFIG_TAB_HTML, r'<input[^>]*id="f-lan-ap-ssid"')
        self.assertRegex(manage.CONFIG_TAB_HTML, r'<output[^>]*id="f-ap-broadcast"')
        self.assertIn('Auto broadcasts EUD Wi-Fi only while this radio is a gateway', manage.CONFIG_TAB_HTML)
        self.functions(manage.CONFIG_TAB_JS, 'populateForm', 'readForm', 'validEudSsid', 'eudStageError')
        self.js.evaluate('''
let appliedEudSsid = '', appliedEudMode = 'wired', appliedEudKey = '';
class TextEncoder { encode(s) { return {length: encodeURIComponent(s).replace(/%../g, 'x').length}; } }
function setVal(id, v) { document.getElementById(id).value = v; }
function setText(id, v) { document.getElementById(id).textContent = v; }
function setChk(id, v) { document.getElementById(id).checked = v; }
function getVal(id) { return document.getElementById(id).value; }
function getChk(id) { return document.getElementById(id).checked; }
''')
        self.js.evaluate('populateForm(' + json.dumps({
            'lan_ap_ssid': 'prefix', 'ap_ssid': PAYLOAD + '-5cc2'}) + ')')
        self.assertEqual(self.js.evaluate('elements["f-ap-broadcast"].textContent'), PAYLOAD + '-5cc2')
        self.assertEqual(self.js.evaluate('elements["f-ap-broadcast"].innerHTML'), '')
        self.assertNotIn('lan_ap_ssid', json.loads(self.js.evaluate('JSON.stringify(readForm())')))
        self.js.evaluate('setVal("f-lan-ap-ssid", "New");')
        self.assertEqual(json.loads(self.js.evaluate('JSON.stringify(readForm())'))['lan_ap_ssid'], 'New')
        self.assertIn('1-27 UTF-8 bytes', self.js.evaluate('eudStageError({lan_ap_ssid: "é".repeat(14)})'))

        for mode in ('wireless', 'auto'):
            with self.subTest(mode=mode):
                self.js.evaluate('populateForm({}); setVal("f-eud", ' + json.dumps(mode) + ');')
                self.js.evaluate('setVal("f-lan-ap-ssid", "Staged"); setVal("f-lan-ap-key", "goodpassword");')
                self.assertIn('name first', self.js.evaluate('eudStageError(readForm())'))
                self.js.evaluate('appliedEudSsid = "Current"; setVal("f-lan-ap-key", "short");')
                self.assertIn('password', self.js.evaluate('eudStageError(readForm())'))
                self.js.evaluate('setVal("f-lan-ap-key", "goodpassword");')
                self.assertEqual(self.js.evaluate('eudStageError(readForm())'), '')
                self.js.evaluate('appliedEudKey = "already-set"; setVal("f-lan-ap-key", "");')
                self.assertEqual(self.js.evaluate('eudStageError(readForm())'), '')

    def test_server_rendered_identity_is_escaped(self):
        with patch.object(manage, 'get_my_hostname', return_value=PAYLOAD), \
                patch.object(manage, 'get_my_ip', return_value=PAYLOAD):
            markup = manage.render_dashboard()
        parsed = Markup(markup)
        self.assertEqual(parsed.tags.count('img'), 1)  # Static logo only.
        self.assertIn(PAYLOAD, ''.join(parsed.text))
        self.assertNotIn('onerror', dict(parsed.attributes))

    def test_registry_keeps_display_punctuation_but_bounds_names(self):
        with tempfile.TemporaryDirectory() as directory:
            registry = Path(directory) / 'registry'
            for name in ("Test's radio", PAYLOAD, 'x' * 254, 'bad\x01name', '  '):
                quoted = name.replace("'", "'\\''")
                registry.write_text(f"NODE_aabbccddeeff_HOSTNAME='{quoted}'\n")
                value = parse_registry(registry)['aabbccddeeff']['HOSTNAME']
                self.assertEqual(value, name if name in ("Test's radio", PAYLOAD) else '')
