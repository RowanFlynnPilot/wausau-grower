"""Package the tool for wausaupilotandreview.com: the files to upload, with every address pointed at the production URL.

The repository's own copy is published on GitHub Pages, and its link previews carry GitHub Pages addresses (set by
tools/build_previews.py). This script leaves that copy alone and writes a second one to dist/garden/ in which those
addresses are the production ones, index.html and sources.html name their canonical address, and index.html has an
og:url. It then zips the folder with a page of upload notes. Upload the folder's contents to the web server so that index.html answers at the
base address, which must end in a slash: the tool's links to sources.html and plant/ are relative.

Usage:  python tools/package_production.py [--base https://wausaupilotandreview.com/garden/]
Run tools/build_previews.py first if a plant, its windows or its drawing changed.
"""
import argparse, os, re, shutil, sys, zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BETA = "https://rowanflynnpilot.github.io/wausau-grower/"
DEFAULT_BASE = "https://wausaupilotandreview.com/garden/"

HANDOFF = """The Wausau Grower {version}: files for {base}

UPLOAD
  Put everything inside the "garden" folder on the web server so that index.html answers at
    {base}
  The address must end in a slash (or /garden must redirect to /garden/): the tool's links to
  sources.html and to the plant/ pages are relative, and break without it.
  Keep the folder structure: index.html, sources.html, og-image.jpg and the plant/ folder side by side.
  There is nothing to install or configure, and no database. Serve the files as they are.

CHECK ONCE IT IS UP
  1. {base} loads, and the footer says "{version}".
  2. Weather & This Week shows a seven-day forecast (it comes from the National Weather Service).
  3. "Sources & methodology" in the footer opens {base}sources.html
  4. {base}plant/tomato.html forwards to the tomato guide.
  5. Paste {base} into a text message or a Slack draft: the preview picture appears.

TO EMBED IN AN ARTICLE (a Custom HTML block)
<iframe id="wausau-grower" src="{base}" title="The Wausau Grower"
        style="width:100%;min-height:900px;border:0" loading="lazy"
        allow="clipboard-write; web-share"></iframe>
<script>
window.addEventListener('message', function (e) {{
  var f = document.getElementById('wausau-grower');
  if (!e.data || e.data.id !== 'wausau-grower') return;
  if (e.data.type === 'wpr-embed-height') f.style.height = e.data.height + 'px';
  if (e.data.type === 'wpr-embed-scroll')
    window.scrollTo({{ top: f.getBoundingClientRect().top + window.scrollY + e.data.top - 12, behavior: 'smooth' }});
  if (e.data.type === 'wpr-embed-event' && typeof window.gtag === 'function') window.gtag('event', e.data.name, e.data.params);
}});
</script>

UPDATES
  Each new version is a new copy of this folder: replace the files on the server with it.
  Source and history: https://github.com/RowanFlynnPilot/wausau-grower
"""


def main():
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default=DEFAULT_BASE, help="the production address, ending in /")
    base = ap.parse_args().base
    if not re.fullmatch(r"https://[^\s\"'<>]+/", base):
        sys.exit("--base must be an https address ending in /")
    out = os.path.join(ROOT, "dist", "garden")
    shutil.rmtree(os.path.join(ROOT, "dist"), ignore_errors=True)
    os.makedirs(out)
    for name in ("index.html", "sources.html", "og-image.jpg"):
        shutil.copy2(os.path.join(ROOT, name), os.path.join(out, name))
    shutil.copytree(os.path.join(ROOT, "plant"), os.path.join(out, "plant"))

    pages = [os.path.join(d, f) for d, _, fs in os.walk(out) for f in fs if f.endswith(".html")]
    for path in pages:
        s = open(path, encoding="utf-8").read().replace(BETA, base)
        rel = os.path.relpath(path, out).replace(os.sep, "/")
        if rel == "index.html":
            tag = f'<link rel="canonical" href="{base}">\n<meta property="og:url" content="{base}">\n'
            assert s.count('<meta property="og:type" content="website">') == 1
            s = s.replace('<meta property="og:type" content="website">', tag + '<meta property="og:type" content="website">')
        elif rel == "sources.html":
            assert s.count("</title>") == 1
            s = s.replace("</title>", f'</title>\n<link rel="canonical" href="{base}sources.html">')
        if BETA in s or "github.io" in s:
            sys.exit(f"{rel} still names the GitHub Pages address")
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            f.write(s)

    index = open(os.path.join(out, "index.html"), encoding="utf-8").read()
    version = re.search(r"The Wausau Grower (v[\d.]+)", index).group(1)
    notes = os.path.join(ROOT, "dist", "UPLOAD-NOTES.txt")   # beside the folder, so it isn't uploaded with it
    with open(notes, "w", encoding="utf-8", newline="\n") as f:
        f.write(HANDOFF.format(base=base, version=version))

    zpath = os.path.join(ROOT, "dist", f"wausau-grower-{version}-garden.zip")
    with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as z:
        for d, _, fs in os.walk(out):
            for f in sorted(fs):
                full = os.path.join(d, f)
                z.write(full, "garden/" + os.path.relpath(full, out).replace(os.sep, "/"))
        z.write(notes, "UPLOAD-NOTES.txt")
    n = sum(len(fs) for _, _, fs in os.walk(out))
    print(f"{version} for {base}: {n} files in dist/garden, {len(pages)} pages re-addressed, zipped to {os.path.relpath(zpath, ROOT)} ({os.path.getsize(zpath) // 1024} KB)")


if __name__ == "__main__":
    main()
