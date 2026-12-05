# Putting The Wausau Grower on wausaupilotandreview.com

The tool runs from its own address, `https://rowanflynnpilot.github.io/wausau-grower/`. WordPress shows it inside a page or an article with one block. Nothing is uploaded, and new versions of the tool appear on their own.

## The block

Paste this into a **Custom HTML** block, exactly as it is:

```html
<iframe id="wausau-grower" src="https://rowanflynnpilot.github.io/wausau-grower/" title="The Wausau Grower"
        style="width:100%;min-height:900px;border:0" data-no-lazy="1"
        allow="clipboard-write; web-share"></iframe>
<p id="wausau-grower-link"><a href="https://rowanflynnpilot.github.io/wausau-grower/">Open The Wausau Grower on its own page</a></p>
<script>
(function () {
  var f = document.getElementById('wausau-grower');
  // a caching plugin may park the frame's address in data-src until the reader scrolls to it
  var at = f.getAttribute('data-src') || f.getAttribute('src'), origin = new URL(at, location.href).origin;
  // a link to this page that names a view (#weather, ?calendar=herbs) opens the tool on that view
  if (location.search || location.hash) {
    var to = at.split(/[?#]/)[0] + location.search + location.hash;
    if (f.hasAttribute('data-src')) f.setAttribute('data-src', to);
    f.src = to;
  }
  window.addEventListener('message', function (e) {
    if (e.origin !== origin || !e.data || e.data.id !== 'wausau-grower') return;
    // the tool reports its height, so the frame is always as tall as its content
    if (e.data.type === 'wpr-embed-height') {
      f.style.height = e.data.height + 'px';
      // tell the tool this page's address, so the links it hands out are this page's
      e.source.postMessage({ type: 'wpr-embed-host', id: 'wausau-grower', url: location.origin + location.pathname }, origin);
      // the tool is up: the plain link under it is only for when it isn't
      var link = document.getElementById('wausau-grower-link');
      if (link) link.style.display = 'none';
    }
    // a link inside the tool switched tabs: bring the tool's tab bar into view
    if (e.data.type === 'wpr-embed-scroll')
      window.scrollTo({ top: f.getBoundingClientRect().top + window.scrollY + e.data.top - 12, behavior: 'smooth' });
    // optional: pass the tool's events to the site's Google Analytics
    if (e.data.type === 'wpr-embed-event' && typeof window.gtag === 'function') window.gtag('event', e.data.name, e.data.params);
  });
})();
</script>
```

## The Garden page

1. Add a new **Page** with the address `/garden/`.
2. Add one **Custom HTML** block and paste the block above.
3. Use the widest page layout the theme offers (full width, no sidebar). The tool is built for a column up to about 1,060 pixels wide and adjusts to anything narrower.
4. The tool shows its own title, "The Wausau Grower," so hide the page's title if the theme allows, or the name appears twice.
5. Publish, then run the check below.

## At the end of an article

Add the same Custom HTML block where the tool should appear, such as the end of an Ask a Master Gardener column. To open it on a particular view, add to the address inside `src`:

| To open on | Use this `src` |
|---|---|
| Weather & This Week | `https://rowanflynnpilot.github.io/wausau-grower/#weather` |
| Ask a Gardener | `https://rowanflynnpilot.github.io/wausau-grower/#ask` |
| The calendar, herbs only | `https://rowanflynnpilot.github.io/wausau-grower/?calendar=herbs` |
| One plant's guide | `https://rowanflynnpilot.github.io/wausau-grower/#plant/tomato` |

Use the block once per page.

## Check after publishing

1. The tool appears with no scrollbar of its own, and the page grows when you open Plant Guides.
2. Weather & This Week shows a seven-day forecast.
3. On a phone, the tool fits the screen without sliding sideways.
4. Open a plant guide, then press Back: the guide closes and you stay on the page.
5. Share (at the bottom of the tool) offers a link.

If the tool shows at a fixed height with its own scrollbar, the `<script>` part of the block was removed when the page was saved. WordPress only keeps scripts for users allowed to post unfiltered HTML (editors and administrators on most sites).

**About this version of the block (December 5, 2026).** WPR's site uses a caching plugin (LiteSpeed) that holds a frame back until the reader scrolls to it. The first block worked for plain visits, but a link that named a view (`/garden/#weather`) opened on the Planting Calendar, because the plugin put the plain address back. This block asks the plugin to leave the frame alone (`data-no-lazy="1"`), copes if it doesn't, only listens to messages from the tool's own address, and shows a plain link under the frame until the tool has loaded. It also tells the tool the page's address, which is what lets shared links come back to WPR's site. Replacing the old block with this one is a paste-over; nothing else on the page changes.

## What readers get from an embed

- The tool matches the article: WPR's flag and the tool's own masthead step aside, and it stays in its light theme.
- Starred plants and notes are kept on the reader's device and follow them across the WPR pages that carry the tool.
- Links the tool hands out belong to the page it's on: Share, a shared garden list, and the reminders all carry that page's address, and open it on the same view. A plant guide's Share link shows the plant's own preview picture and lands on the Garden page with that guide open.
- "Print my calendar" opens the tool's own address (`rowanflynnpilot.github.io`), because a frame can't print itself.
