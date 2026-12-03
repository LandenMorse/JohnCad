// Keeps the parts of a page marked `data-live` (each needs an id) up to date:
// every 15 s, while the tab is visible, the page is fetched again and those
// elements are swapped for their fresh copies. Forms elsewhere on the page are
// left alone, unlike a full reload.
(function () {
    if (!document.querySelector('[data-live]')) return;
    setInterval(async function () {
        if (document.hidden) return;
        try {
            const response = await fetch(location.href, {credentials: 'same-origin'});
            if (!response.ok || response.redirected) return;
            const fresh = new DOMParser().parseFromString(await response.text(), 'text/html');
            document.querySelectorAll('[data-live]').forEach(function (old) {
                const update = fresh.getElementById(old.id);
                if (update) old.replaceWith(update);
            });
        } catch (error) { /* offline for a moment: try again next time */ }
    }, 15000);
})();
