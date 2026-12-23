/**
 * generate-licenses.mjs
 *
 * Scans every installed package in the repo's node_modules directories and the
 * Python backend venv, then regenerates the THIRD_PARTY_NOTICES.md file at the
 * repository root, including the full license texts shipped with the packages.
 *
 * Usage (after installing dependencies in each sub-project):
 *   cd dev-build-tool && node generate-licenses.mjs
 */

import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');

const PROJECTS = [
  { dir: 'backend-legacy', label: 'Backend (legacy Bun / Hono API, reference only)' },
  { dir: 'frontend', label: 'Frontend (React / Vite / Electron / Capacitor)' },
  { dir: 'server-gui', label: 'Server GUI (Electron)' },
  { dir: 'changelog-tool', label: 'Changelog tool (Node CLI)' },
  { dir: 'dev-build-tool', label: 'Dev build tool (Node)' },
  { dir: 'backend', label: 'Backend (Python / FastAPI)' },
];

const OUTPUT = path.join(ROOT, 'THIRD_PARTY_NOTICES.md');
const LICENSE_FILE = /^(unlicen[cs]e|licen[cs]e|copying|notice)([._-].*)?$/i;
const MAX_LICENSE_TEXT = 80_000;

/** Normalize the license field of a package.json into a display string. */
function licenseOf(pkg) {
  if (typeof pkg.license === 'string') return pkg.license || 'UNKNOWN';
  if (pkg.license && typeof pkg.license === 'object' && pkg.license.type) {
    return pkg.license.type;
  }
  if (Array.isArray(pkg.licenses)) {
    return pkg.licenses.map((l) => l.type || 'UNKNOWN').join(' OR ');
  }
  return 'UNKNOWN';
}

function readLicenseFile(fullPath) {
  try {
    const stat = fs.statSync(fullPath);
    if (!stat.isFile() || stat.size === 0 || stat.size > MAX_LICENSE_TEXT) return null;
    const text = fs.readFileSync(fullPath, 'utf8').replace(/^\uFEFF/, '').replace(/\r\n?/g, '\n').trim();
    if (!text || text.includes('\u0000')) return null;
    return text.slice(0, MAX_LICENSE_TEXT);
  } catch {
    return null;
  }
}

/** Collect unique license texts found directly in a package directory. */
function licenseTextsIn(dir) {
  const texts = [];
  const add = (text) => {
    if (text && !texts.includes(text)) texts.push(text);
  };
  let entries;
  try {
    entries = fs.readdirSync(dir, { withFileTypes: true });
  } catch {
    return texts;
  }
  for (const entry of entries) {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) {
      if (entry.name.toLowerCase() === 'licenses') {
        for (const nested of fs.readdirSync(full, { withFileTypes: true })) {
          if (nested.isFile()) add(readLicenseFile(path.join(full, nested.name)));
        }
      }
      continue;
    }
    if (entry.isFile() && LICENSE_FILE.test(entry.name)) add(readLicenseFile(full));
  }
  return texts;
}

/** Scan one node_modules tree for installed packages. */
function scanNodeModules(projectDir) {
  const base = path.join(ROOT, projectDir, 'node_modules');
  const found = new Map();
  if (!fs.existsSync(base)) return found;
  const visit = (dir) => {
    if (!fs.existsSync(dir)) return;
    const pkgPath = path.join(dir, 'package.json');
    if (fs.existsSync(pkgPath)) {
      try {
        const pkg = JSON.parse(fs.readFileSync(pkgPath, 'utf8'));
        if (pkg.name) {
          const key = `${pkg.name}@${pkg.version || ''}`;
          if (!found.has(key)) {
            found.set(key, {
              name: pkg.name,
              version: pkg.version,
              license: licenseOf(pkg),
              texts: licenseTextsIn(dir),
            });
          }
        }
      } catch {
        /* ignore malformed package.json */
      }
    }
    for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
      if (!entry.isDirectory() || entry.name === 'node_modules') continue;
      if (entry.name.startsWith('@')) {
        for (const sub of fs.readdirSync(path.join(dir, entry.name))) {
          visit(path.join(dir, entry.name, sub));
        }
      }
    }
  };
  for (const top of fs.readdirSync(base)) {
    const topPath = path.join(base, top);
    if (!fs.statSync(topPath).isDirectory()) continue;
    if (top.startsWith('@')) {
      // Scoped packages live one level deeper
      for (const sub of fs.readdirSync(topPath)) visit(path.join(topPath, sub));
    } else {
      visit(topPath);
    }
  }
  return found;
}

/** Read direct dependencies (deps + devDeps) declared in package.json. */
function readDirectDeps(projectDir) {
  const pkgPath = path.join(ROOT, projectDir, 'package.json');
  const list = [];
  if (!fs.existsSync(pkgPath)) return list;
  const pkg = JSON.parse(fs.readFileSync(pkgPath, 'utf8'));
  for (const [section, isDev] of [
    ['dependencies', false],
    ['devDependencies', true],
  ]) {
    if (!pkg[section]) continue;
    for (const name of Object.keys(pkg[section]).sort()) {
      list.push({ name, isDev });
    }
  }
  return list;
}

const CLASSIFIER_LICENSES = {
  'MIT License': 'MIT',
  'Apache Software License': 'Apache-2.0',
  'BSD License': 'BSD',
  'ISC License (ISCL)': 'ISC',
  'Mozilla Public License 2.0 (MPL 2.0)': 'MPL-2.0',
  'Python Software Foundation License': 'PSF-2.0',
};

/** Pick the most useful license identifier from Python package metadata. */
function pythonLicense(meta) {
  const expression = (meta['License-Expression'] || '').trim();
  if (expression && expression.length <= 120) return expression;
  const license = (meta.License || '').trim();
  if (license && !license.includes('\n') && license.length <= 200) return license;
  const classifiers = meta.Classifier || [];
  const approved = classifiers.find((c) => c.startsWith('License :: OSI Approved :: '));
  if (approved) {
    const name = approved.slice('License :: OSI Approved :: '.length);
    return CLASSIFIER_LICENSES[name] || name.replace(/ License$/i, '');
  }
  const other = classifiers.find((c) => c.startsWith('License :: '));
  return other ? other.slice('License :: '.length) : 'UNKNOWN';
}

/** Parse the header fields of a Python METADATA file. */
function parseMetadata(text) {
  const headers = {};
  for (const line of text.replace(/\r\n?/g, '\n').split('\n')) {
    if (line === '') break;
    const match = line.match(/^([A-Za-z0-9-]+):\s?(.*)$/);
    if (!match) continue;
    const [, key, value] = match;
    if (key === 'Classifier' || key === 'License-File' || key === 'Requires-Dist') {
      (headers[key] ||= []).push(value.trim());
    } else if (!(key in headers)) {
      headers[key] = value.trim();
    }
  }
  return headers;
}

/** Locate the site-packages directory of the backend virtual environment. */
function pythonSitePackages(projectDir) {
  const venv = path.join(ROOT, projectDir, '.venv');
  const candidates = [path.join(venv, 'Lib', 'site-packages')];
  const lib = path.join(venv, 'lib');
  if (fs.existsSync(lib)) {
    for (const entry of fs.readdirSync(lib)) {
      if (entry.startsWith('python')) candidates.push(path.join(lib, entry, 'site-packages'));
    }
  }
  return candidates.find((dir) => fs.existsSync(dir));
}

/** Scan installed Python distributions from their .dist-info metadata. */
function scanPythonVenv(projectDir) {
  const found = new Map();
  const site = pythonSitePackages(projectDir);
  if (!site) return found;
  for (const entry of fs.readdirSync(site)) {
    if (!entry.endsWith('.dist-info')) continue;
    const dir = path.join(site, entry);
    let meta;
    try {
      meta = parseMetadata(fs.readFileSync(path.join(dir, 'METADATA'), 'utf8'));
    } catch {
      continue;
    }
    if (!meta.Name || !meta.Version) continue;
    const key = `${meta.Name}@${meta.Version}`;
    if (found.has(key)) continue;
    const texts = licenseTextsIn(dir);
    for (const rel of meta['License-File'] || []) {
      for (const candidate of [path.join(dir, 'licenses', rel), path.join(dir, rel)]) {
        const text = readLicenseFile(candidate);
        if (text && !texts.includes(text)) texts.push(text);
      }
    }
    let license = pythonLicense(meta);
    if (license === 'UNKNOWN' && texts.length) {
      const joined = texts.join('\n');
      if (/Permission is hereby granted, free of charge/i.test(joined)) license = 'MIT';
      else if (/Apache License\s+Version 2\.0/i.test(joined)) license = 'Apache-2.0';
      else if (/Redistribution and use in source and binary forms/i.test(joined)) {
        license = /Neither the name|may be used to endorse/i.test(joined) ? 'BSD-3-Clause' : 'BSD-2-Clause';
      } else if (/Mozilla Public License (Version|, v?\.?) ?2\.0/i.test(joined)) license = 'MPL-2.0';
    }
    found.set(key, { name: meta.Name, version: meta.Version, license, texts });
  }
  return found;
}

function requirementName(value) {
  const match = value.trim().match(/^([A-Za-z0-9][A-Za-z0-9._-]*)/);
  return match ? match[1] : value.trim();
}

/** Read direct Python dependencies from pyproject.toml and requirements-build.txt. */
function readDirectPyDeps(projectDir) {
  const list = [];
  const toml = path.join(ROOT, projectDir, 'pyproject.toml');
  if (fs.existsSync(toml)) {
    const text = fs.readFileSync(toml, 'utf8');
    for (const [pattern, isDev] of [
      [/^dependencies\s*=\s*\[([\s\S]*?)^\]/m, false],
      [/^dev\s*=\s*\[([\s\S]*?)^\]/m, true],
    ]) {
      const match = text.match(pattern);
      if (!match) continue;
      for (const item of match[1].matchAll(/["']([^"']+)["']/g)) {
        list.push({ name: requirementName(item[1]), isDev });
      }
    }
  }
  const requirements = path.join(ROOT, projectDir, 'requirements-build.txt');
  if (fs.existsSync(requirements)) {
    for (const raw of fs.readFileSync(requirements, 'utf8').split(/\r?\n/)) {
      const line = raw.replace(/#.*/, '').trim();
      if (!line || line.startsWith('-')) continue;
      list.push({ name: requirementName(line), isDev: true });
    }
  }
  const norm = (value) => value.toLowerCase().replace(/[-_.]/g, '');
  const byName = new Map();
  for (const dep of list) {
    const key = norm(dep.name);
    if (!byName.has(key) || (!dep.isDev && byName.get(key).isDev)) byName.set(key, dep);
  }
  return [...byName.values()];
}

const all = new Map(); // key -> package info
const byProject = {}; // projectLabel -> Map of installed packages

for (const project of PROJECTS) {
  const installed =
    project.dir === 'backend' ? scanPythonVenv(project.dir) : scanNodeModules(project.dir);
  byProject[project.label] = installed;
  for (const [key, info] of installed) {
    if (!all.has(key)) all.set(key, info);
  }
}

// Group everything by license identifier.
const byLicense = new Map();
for (const info of all.values()) {
  if (!byLicense.has(info.license)) byLicense.set(info.license, []);
  byLicense.get(info.license).push(info);
}
const sortedLicenses = [...byLicense.keys()].sort((a, b) => {
  const rank = (l) => (l === 'UNKNOWN' ? 1 : /GPL|AGPL|LGPL/.test(l) ? 0 : 2);
  return rank(a) - rank(b) || a.localeCompare(b);
});

// Group unique license texts with the packages that ship them.
const textsByContent = new Map(); // normalized text -> { text, packages: Set }
let packagesWithoutText = 0;
for (const info of all.values()) {
  if (!info.texts || info.texts.length === 0) packagesWithoutText += 1;
  for (const text of info.texts || []) {
    if (!textsByContent.has(text)) textsByContent.set(text, { text, packages: new Set() });
    textsByContent.get(text).packages.add(`${info.name}@${info.version} (${info.license})`);
  }
}
const uniqueTexts = [...textsByContent.values()].map((entry) => ({
  ...entry,
  packages: [...entry.packages].sort(),
}));
uniqueTexts.sort((a, b) => a.packages[0].localeCompare(b.packages[0]));

const date = new Date().toISOString().slice(0, 10);
const lines = [];
lines.push('# Third-Party Notices');
lines.push('');
lines.push(
  `Kasalix AI Chat incorporates third-party open-source software. This file lists the packages ` +
    `installed by the projects in this repository, their licenses, and the license texts they ship.`,
);
lines.push('');
lines.push(`> Generated on ${date} by \`dev-build-tool/generate-licenses.mjs\`. Do not edit by hand — rerun the script after dependency changes.`);
lines.push('');
lines.push('## Table of contents');
lines.push('');
lines.push('- [Important notices](#important-notices)');
lines.push('- [Direct dependencies](#direct-dependencies)');
lines.push('- [Complete inventory by license](#complete-inventory-by-license)');
lines.push('- [License texts](#license-texts)');
lines.push('');
lines.push('## Important notices');
lines.push('');
lines.push(
  '- Packages below marked **UNKNOWN** do not declare a license in their metadata. Before redistributing ' +
    'the application, verify the intended license of each of these packages with its maintainer.',
);
lines.push(
  '- The full license texts shipped with the installed packages are reproduced in the ' +
    '[License texts](#license-texts) section below. Identical texts are listed once with every package that ships them.',
);
if (packagesWithoutText > 0) {
  lines.push(
    `- ${packagesWithoutText} package(s) do not include a license file in their package directory. ` +
      'Their declared license identifier is listed above; the matching license text can be found under the ' +
      'same identifier in the License texts section.',
  );
}
lines.push('');
lines.push('## Direct dependencies');
lines.push('');
lines.push(
  'The packages the projects declare directly (runtime and development). Their transitive dependencies are ' +
    'covered by the complete inventory below.',
);
lines.push('');
lines.push('| Package | Installed version | License | Used in |');
lines.push('| --- | --- | --- | --- |');
for (const project of PROJECTS) {
  const installed = byProject[project.label];
  const deps =
    project.dir === 'backend' ? readDirectPyDeps(project.dir) : readDirectDeps(project.dir);
  for (const dep of deps) {
    // Match on the dependency name, tolerating -/_ normalization (PyPI names
    // like resvg-py install as resvg_py).
    const norm = (s) => s.toLowerCase().replace(/[-_.]/g, '');
    const key = [...installed.keys()].find((k) => norm(k.split('@')[0]) === norm(dep.name));
    const info = key ? installed.get(key) : null;
    const version = info ? info.version : '(not installed)';
    const license = info ? info.license : '(not installed)';
    lines.push(`| \`${dep.name}\` | ${version} | ${license} | ${dep.isDev ? 'dev — ' : ''}${project.label} |`);
  }
}
lines.push('');
lines.push(`## Complete inventory by license`);
lines.push('');
lines.push(
  `${all.size} distinct package versions are installed across the repository. Inventory is grouped by ` +
    `declared license identifier.`,
);
lines.push('');
for (const license of sortedLicenses) {
  const packages = byLicense.get(license).slice().sort((a, b) => a.name.localeCompare(b.name));
  lines.push(`### ${license} (${packages.length})`);
  lines.push('');
  for (const p of packages) {
    const projects = new Set();
    for (const [label, installed] of Object.entries(byProject)) {
      if (installed.has(`${p.name}@${p.version}`)) projects.add(label);
    }
    const usedIn = projects.size ? ` — ${[...projects].join(', ')}` : '';
    lines.push(`- \`${p.name}@${p.version}\` (${p.license})${usedIn}`);
  }
  lines.push('');
}
lines.push('## License texts');
lines.push('');
lines.push(
  'Each entry below is a license text shipped with the installed packages, followed by the packages ' +
    'that include it. Copyright and attribution lines are kept exactly as they appear in the package.',
);
lines.push('');
for (const entry of uniqueTexts) {
  lines.push(`### License text for ${entry.packages.length} package(s)`);
  lines.push('');
  for (const pkg of entry.packages) lines.push(`- \`${pkg}\``);
  lines.push('');
  // Tilde fences avoid clashes with backticks inside license texts.
  let fence = '~~~~';
  while (entry.text.includes(fence)) fence += '~';
  lines.push(`${fence}text`);
  lines.push(entry.text);
  lines.push(fence);
  lines.push('');
}

fs.writeFileSync(OUTPUT, lines.join('\n'), 'utf8');
console.log(`Wrote ${OUTPUT}`);
console.log(
  `${all.size} distinct packages, ${byLicense.size} license identifiers, ` +
    `${uniqueTexts.length} unique license texts, ${packagesWithoutText} packages without a license file.`,
);
const unknown = byLicense.get('UNKNOWN') || [];
if (unknown.length) {
  console.log(`Packages with UNKNOWN license: ${unknown.map((p) => p.name).join(', ')}`);
}
