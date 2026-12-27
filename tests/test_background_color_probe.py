"""Test optional DRM API detection without installing or loading a module."""

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class BackgroundColorProbeTest(unittest.TestCase):
    def run_probe(self, error='', atomic_missing=False, colorop_api='funcs', extra_args=()):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            kernel = directory / 'kernel'
            kernel.mkdir()
            (kernel / 'Makefile').touch()
            invocations = directory / 'make-args.log'
            executable = directory / 'make'
            executable.write_text(f'#!{sys.executable}\n' + '''import os, pathlib, sys
with open(os.environ['INVOCATIONS_LOG'], 'a', encoding='utf-8') as log:
    log.write(' '.join(sys.argv[1:]) + '\\n')
module = pathlib.Path(next(arg[2:] for arg in sys.argv if arg.startswith('M=')))
source = (module / 'probe.c').read_text()
if module.name == 'background':
    assert 'module_init(probe_init)' in source
    assert 'drm_crtc_attach_background_color_property(NULL)' in source
    assert all('DRM_ARGB64_GET' + channel in source for channel in 'RGB')
    error = os.environ.get('PROBE_ERROR', '')
elif module.name == 'colorop-funcs':
    assert 'struct drm_colorop_funcs probe_colorop_funcs' in source
    assert '&probe_colorop_funcs' in source
    assert 'drm_colorop_destroy' in source
    error = '' if os.environ['COLOROP_API'] == 'funcs' else 'incomplete type drm_colorop_funcs'
elif module.name == 'colorop-legacy':
    assert 'struct drm_colorop_funcs' not in source
    assert 'drm_plane_colorop_curve_1d_init' in source
    error = '' if os.environ['COLOROP_API'] == 'legacy' else 'unsupported colorop API'
else:
    error = "probe.c:7: error: invalid use of undefined type 'struct drm_atomic_commit'" if os.environ.get('ATOMIC_MISSING') else ''
if error:
    print(error, file=sys.stderr)
    sys.exit(1)
''')
            executable.chmod(0o755)
            header = directory / 'features.h'
            header.write_text('previous header\n')
            env = dict(os.environ, PATH=f'{directory}:/usr/bin:/bin', PROBE_ERROR=error,
                       COLOROP_API=colorop_api,
                       ATOMIC_MISSING='1' if atomic_missing else '',
                       INVOCATIONS_LOG=str(invocations))
            result = subprocess.run(['/bin/sh', str(ROOT / 'scripts/probe-drm-atomic-api.sh'),
                                     '--kdir', str(kernel), '--output', str(header), *extra_args],
                                    env=env, capture_output=True, text=True)
            self._last_invocations = invocations.read_text().splitlines() if invocations.exists() else []
            return result, header.read_text()

    def test_llvm_and_cc_flags_propagate_to_kbuild_probes(self):
        result, _ = self.run_probe(extra_args=('--llvm',))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertGreaterEqual(len(self._last_invocations), 3)
        for line in self._last_invocations:
            self.assertIn('LLVM=1', line.split())

        result, _ = self.run_probe(extra_args=('--cc', 'clang'))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertGreaterEqual(len(self._last_invocations), 3)
        for line in self._last_invocations:
            self.assertIn('CC=clang', line.split())
            self.assertNotIn('LLVM=1', line.split())

    @unittest.skipUnless(shutil.which('make'), 'make is not installed')
    def test_makefile_selects_toolchain_from_kernel_config(self):
        cases = (
            ('', '', '', 'nm'),
            ('CONFIG_CC_IS_CLANG=y\nCONFIG_LD_IS_LLD=y\n', 'LLVM=1', '--llvm', 'llvm-nm'),
            ('CONFIG_CC_IS_CLANG=y\n', 'CC=clang', '--cc clang', 'nm'),
        )
        for config_text, expected_tc, expected_probe, expected_nm in cases:
            with self.subTest(config=config_text.strip() or 'gcc'):
                with tempfile.TemporaryDirectory() as tmp:
                    kdir = Path(tmp)
                    (kdir / 'include/config').mkdir(parents=True)
                    (kdir / 'include/config/auto.conf').write_text(config_text, encoding='utf-8')
                    probe_mk = kdir / 'inspect.mk'
                    probe_mk.write_text(
                        f'include {ROOT / "src/vkms/Makefile"}\n'
                        'print-tc:\n'
                        '\t@printf "%s|%s|%s\\n" "$(KBUILD_TOOLCHAIN)" "$(PROBE_TOOLCHAIN)" "$(VKMS_NM)"\n',
                        encoding='utf-8',
                    )
                    res = subprocess.run(
                        ['make', '-s', '-f', str(probe_mk), f'KDIR={kdir}', 'print-tc'],
                        capture_output=True, text=True, check=True,
                    )
                    self.assertEqual(
                        res.stdout.strip(),
                        f'{expected_tc}|{expected_probe}|{expected_nm}',
                    )

    def test_supported_api(self):
        result, header = self.run_probe()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('VKMS_OOT_HAS_DRM_BACKGROUND_COLOR 1', header)
        self.assertIn('VKMS_OOT_HAS_DRM_COLOROP_FUNCS 1', header)

    def test_legacy_colorop_api_uses_compatibility_calls(self):
        result, header = self.run_probe(colorop_api='legacy')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('VKMS_OOT_HAS_DRM_COLOROP_FUNCS 0', header)

    def test_unknown_colorop_api_fails_closed(self):
        result, header = self.run_probe(colorop_api='broken')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('failed for both supported signatures', result.stderr)
        self.assertEqual(header, 'previous header\n')

    def test_missing_optional_api_uses_fallback(self):
        errors = [
            "probe.c:9: error: implicit declaration of function 'drm_crtc_attach_background_color_property'",
            "probe.c:10: error: 'struct drm_crtc_state' has no member named 'background_color'",
            "probe.c:10: error: implicit declaration of function 'DRM_ARGB64_GETR'",
            'ERROR: modpost: "drm_crtc_attach_background_color_property" [probe.ko] undefined!',
        ]
        for error in errors:
            with self.subTest(error=error):
                result, header = self.run_probe(error)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn('VKMS_OOT_HAS_DRM_BACKGROUND_COLOR 0', header)

    def test_unrelated_build_failure_is_not_hidden(self):
        result, header = self.run_probe('fatal error: linux/module.h: No such file or directory')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('failed for reasons other than an absent API', result.stderr)
        self.assertEqual(header, 'previous header\n')

    def test_atomic_type_probe_remains_independent(self):
        result, header = self.run_probe(atomic_missing=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('VKMS_OOT_HAS_DRM_ATOMIC_COMMIT 0', header)
        self.assertIn('VKMS_OOT_HAS_DRM_BACKGROUND_COLOR 1', header)


if __name__ == '__main__':
    unittest.main()
