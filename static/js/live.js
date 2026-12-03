// Keeps the parts of a page marked `data-live` (each needs an id) up to date:
// every 15 s, while the tab is visible, the page is fetched again and those
// elements are swapped for their fresh copies. Forms elsewhere on the page are
// left alone, unlike a full reload. While something is waiting on the print
// agent (an `.is-pending` element) it checks every 3 s instead.
//
// Also: a form with `data-busy="..."` shows that text with a spinner once
// sent, and can't be sent twice.
document.addEventListener('submit', function (event) {
    const form = event.target;
    const button = form.querySelector('button[type="submit"]');
    if (!form.dataset.busy || !button) return;
    const spinner = document.createElement('span');
    spinner.className = 'spinner';
    button.replaceChildren(spinner, form.dataset.busy + '…');
    button.disabled = true;
});

(function () {
    if (!document.querySelector('[data-live]')) return;
    async function refresh() {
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
    }
    (function schedule() {
        const wait = document.querySelector('.is-pending') ? 3000 : 15000;
        setTimeout(function () { refresh().then(schedule); }, wait);
    })();
})();
