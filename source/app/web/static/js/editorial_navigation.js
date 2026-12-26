/* A user's feed context is shared with article tabs; scroll belongs to each view. */
(() => {
    const config = JSON.parse(document.getElementById('feed-context-config').textContent);
    const key = `inew:feed:${config.userId}`;
    const read = () => { try { return JSON.parse(localStorage.getItem(key) || 'null'); } catch (_) { return null; } };
    const previous = read();
    if (!location.search && previous?.url && previous.url !== location.pathname && sessionStorage.getItem(`${key}:restore`) !== 'no') {
        location.replace(previous.url); return;
    }
    const context = {url: location.pathname + location.search, postIds: config.postIds, nextPage: config.nextPage,
                     scroll: previous?.url === location.pathname + location.search ? previous.scroll || 0 : 0};
    const scroller = document.querySelector('main.overflow-y-auto');
    const remember = () => { try { context.scroll = scroller ? scroller.scrollTop : scrollY; localStorage.setItem(key, JSON.stringify(context)); } catch (_) {} };
    try { localStorage.setItem(key, JSON.stringify(context)); } catch (_) {}
    if (context.scroll) requestAnimationFrame(() => { if (scroller) scroller.scrollTop = context.scroll; else scrollTo(0, context.scroll); });
    let timer;
    (scroller || window).addEventListener('scroll', () => { clearTimeout(timer); timer = setTimeout(remember, 150); }, {passive: true});
    addEventListener('pagehide', remember);
    document.querySelectorAll('a[href^="/posts/"], form[action^="/posts/"]').forEach(element => {
        const attribute = element.tagName === 'FORM' ? 'action' : 'href';
        const url = new URL(element.getAttribute(attribute), location.origin);
        url.searchParams.set('return_to', context.url);
        element.setAttribute(attribute, url.pathname + url.search);
        element.addEventListener(element.tagName === 'FORM' ? 'submit' : 'click', remember);
    });
})();
