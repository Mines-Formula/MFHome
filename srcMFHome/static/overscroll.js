const content = document.querySelector(".page-content");
const reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)");
let distance = 0;
let releaseTimer;
let touchY;

function release() {
    if (!distance) return;
    clearTimeout(releaseTimer);
    distance = 0;
    content.classList.remove("is-pulling");
    content.style.removeProperty("--pull");
}

function pull(delta) {
    const page = document.scrollingElement;
    if (reducedMotion.matches || delta <= 0 ||
        page.scrollTop + page.clientHeight < page.scrollHeight - 1) {
        release();
        return;
    }

    // Increase resistance near the limit, keeping the content below the masthead.
    distance += delta;
    const offset = 22 * (1 - Math.exp(-distance / 150));
    content.classList.add("is-pulling");
    content.style.setProperty("--pull", `-${offset}px`);
}

window.addEventListener("wheel", event => {
    if (event.ctrlKey || event.shiftKey || Math.abs(event.deltaX) > Math.abs(event.deltaY)) return;
    const unit = event.deltaMode === WheelEvent.DOM_DELTA_LINE ? 16 :
        event.deltaMode === WheelEvent.DOM_DELTA_PAGE ? window.innerHeight : 1;
    pull(event.deltaY * unit);
    clearTimeout(releaseTimer);
    if (distance) releaseTimer = setTimeout(release, 100);
}, { passive: true });

window.addEventListener("touchstart", event => {
    release();
    touchY = event.touches[0].clientY;
}, { passive: true });

window.addEventListener("touchmove", event => {
    if (event.touches.length !== 1) return;
    const nextY = event.touches[0].clientY;
    pull(touchY - nextY);
    touchY = nextY;
}, { passive: true });

window.addEventListener("touchend", release);
window.addEventListener("touchcancel", release);
window.addEventListener("pagehide", release);
reducedMotion.addEventListener("change", release);
