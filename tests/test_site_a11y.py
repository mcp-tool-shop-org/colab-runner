"""Accessibility, contrast, reflow, and dependency checks for site/."""

from __future__ import annotations

import json
import os
import re
import tomllib
import unittest
from html.parser import HTMLParser
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SITE_DIR = REPO_ROOT / "site"
DIST_DIR = SITE_DIR / "dist"
CI_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"
REQUIRE_SITE_DIST_ENV = "COLAB_RUNNER_REQUIRE_SITE_DIST"


def _hex_to_rgb(color: str) -> tuple[float, float, float]:
    value = color.strip().lstrip("#")
    assert len(value) == 6, f"Expected 6-digit hex color, got {color!r}"
    return (
        int(value[0:2], 16) / 255.0,
        int(value[2:4], 16) / 255.0,
        int(value[4:6], 16) / 255.0,
    )


def _relative_luminance(color: str) -> float:
    def linearize(channel: float) -> float:
        return channel / 12.92 if channel <= 0.04045 else ((channel + 0.055) / 1.055) ** 2.4

    r, g, b = (linearize(c) for c in _hex_to_rgb(color))
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast_ratio(fg: str, bg: str) -> float:
    l1 = _relative_luminance(fg)
    l2 = _relative_luminance(bg)
    lighter, darker = (l1, l2) if l1 >= l2 else (l2, l1)
    return (lighter + 0.05) / (darker + 0.05)


def _extract_css_vars(css: str, selector_substring: str) -> dict[str, str]:
    pattern = re.compile(r"([^{}]+)\{([^{}]*)\}", re.S)
    tokens: dict[str, str] = {}
    for match in pattern.finditer(css):
        selector = " ".join(match.group(1).split())
        if selector_substring in selector:
            for name, val in re.findall(r"(--[a-zA-Z0-9-]+)\s*:\s*(#[0-9a-fA-F]{6})\s*;", match.group(2)):
                tokens[name] = val.lower()
    return tokens


class SiteA11yTest(unittest.TestCase):
    def test_site_package_versions_and_overrides(self) -> None:
        pkg = json.loads((SITE_DIR / "package.json").read_text(encoding="utf-8"))
        deps = pkg["dependencies"]
        overrides = pkg["overrides"]

        assert deps["@mcptoolshop/site-theme"] == "^2.4.1"
        assert overrides["postcss-selector-parser"] == "^7.2.1"
        assert overrides["css-what"] == "^8.1.0"
        assert overrides["domutils"] == "^4.1.2"

    def test_global_css_contrast_reflow_and_targets(self) -> None:
        css = (SITE_DIR / "src" / "styles" / "global.css").read_text(encoding="utf-8")

        theme_vars = _extract_css_vars(css, "@theme")
        assert theme_vars["--color-edge"] == "#71717a"
        assert theme_vars["--color-edge-interactive"] == "#71717a"

        for bg in ("#09090b", "#0c0c0f", "#18181b", "#ffffff", "#f4f4f5"):
            assert contrast_ratio(theme_vars["--color-edge"], bg) >= 3.0, (
                f"--color-edge contrast on {bg} must be >= 3.0"
            )
            assert contrast_ratio(theme_vars["--color-edge-interactive"], bg) >= 3.0, (
                f"--color-edge-interactive contrast on {bg} must be >= 3.0"
            )

        assert "overflow-x: clip;" in css
        assert "min-width: 0;" in css
        assert "max-width: 100%;" in css
        assert "flex-wrap: wrap;" in css
        assert "div:has(> table)" in css
        assert "overflow-x: auto;" in css
        assert ":not(pre) > code" in css
        assert "overflow-wrap: anywhere;" in css
        assert ":focus-visible" in css

        layer_match = re.search(r"@layer\s+components\s*\{([\s\S]*)\}", css)
        assert layer_match is not None, "SC 2.5.8 target rules must live inside @layer components"
        layer_body = layer_match.group(1)
        assert "min-height: 24px;" in layer_body
        assert "min-width: 24px;" in layer_body
        assert "[data-site-theme-copy]" in layer_body
        assert "header a" in layer_body
        assert "footer a" in layer_body

    def test_starlight_custom_css_dark_and_light_wcag_contrast(self) -> None:
        css = (SITE_DIR / "src" / "styles" / "starlight-custom.css").read_text(encoding="utf-8")

        # Dark tokens must not be declared on bare `:root`
        for match in re.finditer(r"([^{}]+)\{([^{}]*)\}", css):
            selector = " ".join(match.group(1).split())
            if "--sl-color-bg" in match.group(2):
                assert re.fullmatch(r":root\s*,?", selector) is None, (
                    f"Bare :root selector must not hold Starlight dark tokens: {selector!r}"
                )

        assert ":root:not([data-theme='light'])" in css
        assert ":root:not([data-theme='light']) ::backdrop" in css
        assert ":root[data-theme='light']" in css
        assert "[data-theme='light'] ::backdrop" in css

        dark = _extract_css_vars(css, ":root:not([data-theme='light'])")
        light = _extract_css_vars(css, ":root[data-theme='light']")

        # Dark mode contrast checks
        for bg in (dark["--sl-color-bg"], dark["--sl-color-gray-6"]):
            assert contrast_ratio(dark["--sl-color-white"], bg) >= 4.5
            assert contrast_ratio(dark["--sl-color-text"], bg) >= 4.5
            assert contrast_ratio(dark["--sl-color-text-accent"], bg) >= 4.5
            assert contrast_ratio(dark["--sl-color-gray-3"], bg) >= 4.5
            assert contrast_ratio(dark["--sl-color-hairline"], bg) >= 3.0
            assert contrast_ratio(dark["--sl-color-hairline-light"], bg) >= 3.0
        assert contrast_ratio(dark["--sl-color-text-invert"], dark["--sl-color-accent"]) >= 4.5

        # Light mode contrast checks (WCAG 2.2 AA)
        assert light["--sl-color-bg"] == "#ffffff"
        assert light["--sl-color-gray-6"] == "#f4f4f5"
        assert light["--sl-color-hairline"] == "#71717a"
        for bg in ("#ffffff", "#f4f4f5"):
            assert contrast_ratio(light["--sl-color-white"], bg) >= 4.5
            assert contrast_ratio(light["--sl-color-text"], bg) >= 4.5
            assert contrast_ratio(light["--sl-color-text-accent"], bg) >= 4.5
            assert contrast_ratio(light["--sl-color-accent"], bg) >= 4.5
            assert contrast_ratio(light["--sl-color-accent-high"], bg) >= 4.5
            assert contrast_ratio(light["--sl-color-gray-3"], bg) >= 4.5
            assert contrast_ratio(light["--sl-color-gray-2"], bg) >= 4.5
            assert contrast_ratio(light["--sl-color-gray-1"], bg) >= 4.5
            assert contrast_ratio(light["--sl-color-hairline"], bg) >= 3.0
            assert contrast_ratio(light["--sl-color-hairline-light"], bg) >= 3.0
        assert contrast_ratio(light["--sl-color-text-invert"], light["--sl-color-accent"]) >= 4.5
        assert contrast_ratio(light["--sl-color-text-accent"], light["--sl-color-accent-low"]) >= 4.5

        # Search input placeholder uses --sl-color-gray-3 on --sl-color-black at opacity: 1 (WCAG 2.2 SC 1.4.3 AA)
        assert contrast_ratio(dark["--sl-color-gray-3"], dark["--sl-color-black"]) >= 4.5
        assert contrast_ratio(light["--sl-color-gray-3"], light["--sl-color-black"]) >= 4.5

        # Keyboard-scrollable table wrapper keeps inner tables at display: table (WCAG 2.2 SC 2.1.1)
        table_rule = re.search(r"\.sl-table-scroll\s*>\s*table\s*\{([^}]*)\}", css, re.S)
        assert table_rule is not None, ".sl-table-scroll > table rule missing in starlight-custom.css"
        assert "display: table;" in table_rule.group(1)
        assert "overflow-x: visible;" in table_rule.group(1)

    def test_astro_config_and_component_wiring(self) -> None:
        astro_cfg = (SITE_DIR / "astro.config.mjs").read_text(encoding="utf-8")
        assert re.search(r"alt:\s*''", astro_cfg), "Starlight logo.alt must be empty string"
        assert "replacesTitle: false" in astro_cfg
        assert "focusableCodeBlocksPlugin" in astro_cfg
        assert "Search: './src/components/Search.astro'" in astro_cfg
        assert "MarkdownContent: './src/components/MarkdownContent.astro'" in astro_cfg

        search_src = (SITE_DIR / "src" / "components" / "Search.astro").read_text(encoding="utf-8")
        assert "import { Icon } from '@astrojs/starlight/components';" in search_src
        assert re.search(r'<kbd[^>]*aria-hidden="true"', search_src)
        assert "border: 1px solid var(--sl-color-hairline);" in search_src
        placeholder_rule = re.search(
            r"#starlight__search\s+\.pagefind-ui__search-input::placeholder\s*\{([^}]*)\}",
            search_src,
            re.S,
        )
        assert placeholder_rule is not None, "Search.astro must override .pagefind-ui__search-input::placeholder"
        assert "color: var(--sl-color-gray-3);" in placeholder_rule.group(1)
        assert "opacity: 1;" in placeholder_rule.group(1)
        assert 'role="status"' in search_src
        assert 'aria-live="polite"' in search_src
        assert 'aria-atomic="true"' in search_src
        assert "data-search-status" in search_src
        assert "MutationObserver" in search_src
        assert ".pagefind-ui__message" in search_src

        md_src = (SITE_DIR / "src" / "components" / "MarkdownContent.astro").read_text(encoding="utf-8")
        assert "sl-table-scroll" in md_src
        assert 'tabindex="0"' in md_src
        assert 'role="region"' in md_src
        assert "deduplicatePreRegionLabels" in md_src

        index_src = (SITE_DIR / "src" / "pages" / "index.astro").read_text(encoding="utf-8")
        assert "ResizeObserver" in index_src
        assert "data-a11y-scroll" in index_src
        assert "role" in index_src
        assert "tabindex" in index_src

    def test_ci_builds_site_before_running_html_a11y_tests(self) -> None:
        ci_text = CI_WORKFLOW.read_text(encoding="utf-8")

        setup_node_pos = ci_text.find("uses: actions/setup-node@")
        site_build_pos = ci_text.find("- name: Site build")
        verify_pos = ci_text.find("- name: Verify (lint, typecheck, tests, smoke)")
        coverage_pos = ci_text.find("- name: Coverage (floor 90)")

        assert setup_node_pos != -1, "ci.yml must configure Node before building site/"
        assert site_build_pos != -1, "ci.yml must define a Site build step"
        assert verify_pos != -1, "ci.yml must define a Verify step"
        assert coverage_pos != -1, "ci.yml must define a Coverage step"
        assert setup_node_pos < site_build_pos < verify_pos < coverage_pos, (
            "ci.yml must run setup-node and Site build before Verify and Coverage "
            "so BuiltSiteA11yTest executes against real built HTML"
        )
        assert REQUIRE_SITE_DIST_ENV in ci_text[verify_pos:coverage_pos], (
            f"ci.yml Verify step must set {REQUIRE_SITE_DIST_ENV} so missing site/dist fails closed"
        )
        assert REQUIRE_SITE_DIST_ENV in ci_text[coverage_pos:], (
            f"ci.yml Coverage step must set {REQUIRE_SITE_DIST_ENV} so missing site/dist fails closed"
        )

    def test_ci_skips_codecov_oidc_upload_on_fork_prs(self) -> None:
        ci_text = CI_WORKFLOW.read_text(encoding="utf-8")
        marker = "- name: Upload coverage to Codecov"
        start = ci_text.find(marker)
        assert start != -1, "ci.yml must define an Upload coverage to Codecov step"
        next_step = ci_text.find("\n      - name:", start + len(marker))
        step_block = ci_text[start:] if next_step == -1 else ci_text[start:next_step]

        if_match = re.search(r"^\s*if:\s*(.+)$", step_block, re.M)
        assert if_match is not None, "Codecov upload step must define an if: condition"
        cond = if_match.group(1).strip()
        expected_guard = (
            "matrix.python-version == '3.12' && "
            "(github.event_name != 'pull_request' || "
            "github.event.pull_request.head.repo.full_name == github.repository)"
        )
        assert expected_guard in cond, f"Codecov step if: must guard fork PRs safely, got {cond!r}"
        assert "use_oidc: true" in step_block


class _DocInspector(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.stack: list[tuple[str, dict[str, str]]] = []
        self.imgs: list[dict[str, str]] = []
        self.kbds: list[dict[str, str]] = []
        self.tables_parents: list[dict[str, str] | None] = []
        self.pre_regions: list[dict[str, str]] = []
        self.badge_spans: list[dict[str, str]] = []
        self.copy_buttons: list[dict[str, str]] = []
        self.links: list[dict[str, str]] = []
        self.search_status_regions: list[dict[str, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k: ("" if v is None else v) for k, v in attrs}
        parent = self.stack[-1][1] if self.stack else None

        if tag == "img":
            self.imgs.append(attr_map)
        elif tag == "kbd":
            self.kbds.append(attr_map)
        elif tag == "table":
            self.tables_parents.append(parent)
        elif tag == "pre" and attr_map.get("role") == "region":
            self.pre_regions.append(attr_map)
        elif tag == "span" and "rounded-xl" in attr_map.get("class", "") and "h-8" in attr_map.get("class", ""):
            self.badge_spans.append(attr_map)
        elif tag == "button" and "data-site-theme-copy" in attr_map:
            self.copy_buttons.append(attr_map)
        elif tag == "a":
            self.links.append(attr_map)
        elif tag == "div" and "data-search-status" in attr_map:
            self.search_status_regions.append(attr_map)

        if tag not in {"img", "meta", "link", "br", "hr", "input", "source"}:
            self.stack.append((tag, attr_map))

    def handle_endtag(self, tag: str) -> None:
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                del self.stack[i:]
                break


def _parse_html(path: Path) -> _DocInspector:
    parser = _DocInspector()
    parser.feed(path.read_text(encoding="utf-8"))
    return parser


class BuiltSiteA11yTest(unittest.TestCase):
    def _require_dist_dir(self) -> Path:
        if not DIST_DIR.is_dir():
            if os.environ.get(REQUIRE_SITE_DIST_ENV) == "1":
                self.fail(
                    f"Expected built docs site at {DIST_DIR} when "
                    f"{REQUIRE_SITE_DIST_ENV}=1; run `npm run build` in site/ before tests."
                )
            self.skipTest("site/dist not built")
        return DIST_DIR

    def test_missing_dist_fails_closed_when_required(self) -> None:
        missing = SITE_DIR / "__nonexistent_dist_for_test__"
        with mock.patch(f"{__name__}.DIST_DIR", missing):
            with mock.patch.dict(os.environ, {REQUIRE_SITE_DIST_ENV: "1"}, clear=False):
                with self.assertRaises(AssertionError):
                    self._require_dist_dir()
            with mock.patch.dict(os.environ, {REQUIRE_SITE_DIST_ENV: ""}, clear=False):
                with self.assertRaises(unittest.SkipTest):
                    self._require_dist_dir()

    def test_built_landing_page_a11y(self) -> None:
        dist_dir = self._require_dist_dir()
        index_html = dist_dir / "index.html"
        assert index_html.is_file()
        doc = _parse_html(index_html)

        assert doc.badge_spans, "Expected header logoBadge span"
        assert doc.badge_spans[0].get("aria-hidden") == "true"
        assert len(doc.copy_buttons) >= 1, "Expected site-theme v2.4.x copy buttons"
        assert any("handbook/" in a.get("href", "") for a in doc.links), "Expected handbook nav link"

    def test_built_handbook_pages_a11y(self) -> None:
        dist_dir = self._require_dist_dir()
        pages = sorted((dist_dir / "handbook").rglob("index.html"))
        assert pages, "Expected built Starlight handbook pages"

        total_tables = 0
        total_pres = 0

        for page in pages:
            doc = _parse_html(page)

            logo_imgs = [img for img in doc.imgs if "logo" in img.get("src", "")]
            assert logo_imgs, f"{page}: expected Starlight logo img"
            for img in logo_imgs:
                assert img.get("alt") == "", f"{page}: logo img alt must be empty string"

            # Outer search shortcut kbd wrapper must be aria-hidden="true"
            search_kbds = [k for k in doc.kbds if "md:sl-flex" in k.get("class", "")]
            assert search_kbds, f"{page}: expected Starlight search <kbd> shortcut"
            for k in search_kbds:
                assert k.get("aria-hidden") == "true", f"{page}: search <kbd> must be aria-hidden"

            # Search modal must expose a polite status live region for dynamic Pagefind counts (WCAG 2.2 SC 4.1.3)
            assert doc.search_status_regions, f"{page}: expected Starlight search status live region"
            for region in doc.search_status_regions:
                assert region.get("role") == "status", f"{page}: search status region must have role=status"
                assert region.get("aria-live") == "polite", f"{page}: search status region must have aria-live=polite"
                assert region.get("aria-atomic") == "true", f"{page}: search status region must have aria-atomic=true"

            # Every rendered table must be wrapped in a focusable scroll region with unique aria-label
            table_labels: list[str] = []
            for parent in doc.tables_parents:
                assert parent is not None, f"{page}: table missing wrapper"
                assert "sl-table-scroll" in parent.get("class", ""), f"{page}: table missing sl-table-scroll wrapper"
                assert parent.get("tabindex") == "0", f"{page}: table wrapper missing tabindex=0"
                assert parent.get("role") == "region", f"{page}: table wrapper missing role=region"
                label = parent.get("aria-label", "").strip()
                assert label, f"{page}: table wrapper missing aria-label"
                table_labels.append(label)
            assert len(table_labels) == len(set(table_labels)), (
                f"{page}: duplicate table region aria-labels: {table_labels}"
            )
            total_tables += len(table_labels)

            # Every <pre role="region"> must have tabindex="0" and page-unique aria-label
            pre_labels: list[str] = []
            for pre in doc.pre_regions:
                assert pre.get("tabindex") == "0", f"{page}: <pre role=region> missing tabindex=0"
                label = pre.get("aria-label", "").strip()
                assert label, f"{page}: <pre role=region> missing aria-label"
                pre_labels.append(label)
            assert len(pre_labels) == len(set(pre_labels)), (
                f"{page}: duplicate <pre role=region> aria-labels: {pre_labels}"
            )
            total_pres += len(pre_labels)

        assert total_tables > 0, "Expected at least one rendered handbook table"
        assert total_pres > 0, "Expected at least one rendered handbook code block"


def _norm_pkg(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _parse_req(req: str) -> tuple[str, str]:
    match = re.fullmatch(r"\s*([A-Za-z0-9._-]+)\s*(.*)", req)
    assert match is not None, f"Could not parse requirement {req!r}"
    return _norm_pkg(match.group(1)), match.group(2).replace(" ", "")


class LockfileSyncTest(unittest.TestCase):
    """Guard against uv.lock / requirements/dev.* drifting from pyproject.toml."""

    def test_uv_lock_and_requirements_match_pyproject(self) -> None:
        pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        uv_lock = tomllib.loads((REPO_ROOT / "uv.lock").read_text(encoding="utf-8"))

        project = pyproject["project"]
        assert uv_lock.get("requires-python") == project["requires-python"]

        packages = {_norm_pkg(pkg["name"]): pkg for pkg in uv_lock.get("package", [])}
        assert "colab-runner" in packages, "uv.lock must contain a colab-runner package entry"
        root_pkg = packages["colab-runner"]
        assert root_pkg["version"] == project["version"], (
            f"uv.lock version {root_pkg['version']!r} drifted from pyproject.toml {project['version']!r}"
        )

        expected_dev = dict(_parse_req(r) for r in project["optional-dependencies"]["dev"])

        # uv.lock optional-dependencies.dev and metadata.requires-dist must match pyproject.toml
        lock_dev_names = {
            _norm_pkg(dep["name"])
            for dep in root_pkg.get("optional-dependencies", {}).get("dev", [])
        }
        assert lock_dev_names == set(expected_dev), (
            f"uv.lock dev extras {sorted(lock_dev_names)} drifted from pyproject.toml {sorted(expected_dev)}"
        )

        lock_meta_dev = {
            _norm_pkg(dep["name"]): dep.get("specifier", "").replace(" ", "")
            for dep in root_pkg.get("metadata", {}).get("requires-dist", [])
            if dep.get("marker") == "extra == 'dev'"
        }
        assert lock_meta_dev == expected_dev, (
            f"uv.lock requires-dist dev specifiers {lock_meta_dev} drifted from pyproject.toml {expected_dev}"
        )

        # requirements/dev.in must match pyproject.toml dev extras
        dev_in_lines = [
            line.strip()
            for line in (REPO_ROOT / "requirements" / "dev.in").read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
        dev_in = dict(_parse_req(line) for line in dev_in_lines)
        assert dev_in == expected_dev, (
            f"requirements/dev.in {dev_in} drifted from pyproject.toml {expected_dev}"
        )

        # Every pinned package in requirements/dev.txt must exist in uv.lock, and exact pins in pyproject.toml must match
        dev_txt_pins: dict[str, str] = {}
        for line in (REPO_ROOT / "requirements" / "dev.txt").read_text(encoding="utf-8").splitlines():
            match = re.match(r"^([A-Za-z0-9._-]+)==([^\s\\]+)", line)
            if match:
                dev_txt_pins[_norm_pkg(match.group(1))] = match.group(2)

        for pkg_name in dev_txt_pins:
            assert pkg_name in packages, f"requirements/dev.txt package {pkg_name!r} is missing from uv.lock"

        for pkg_name, spec in expected_dev.items():
            assert pkg_name in packages, f"pyproject.toml dev dep {pkg_name!r} is missing from uv.lock"
            if spec.startswith("=="):
                pinned = spec[2:]
                assert packages[pkg_name]["version"] == pinned, (
                    f"uv.lock {pkg_name}=={packages[pkg_name]['version']} != pyproject.toml {pinned}"
                )
                assert dev_txt_pins.get(pkg_name) == pinned, (
                    f"requirements/dev.txt {pkg_name}=={dev_txt_pins.get(pkg_name)} != pyproject.toml {pinned}"
                )

    def test_ci_triggers_on_uv_lock(self) -> None:
        ci_text = CI_WORKFLOW.read_text(encoding="utf-8")
        assert '- "uv.lock"' in ci_text, "ci.yml push paths must include uv.lock"
