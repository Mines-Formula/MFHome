const content = document.querySelector(".page-content");
const masthead = document.querySelector(".masthead");
const heading = masthead.querySelector(".masthead-inner");
const reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)");
const maxPull = 46;
let target = 0;
let offset = 0;
let lastFrame = 0;
let frame;
let touchY;

function reset() {
    cancelAnimationFrame(frame);
    frame = undefined;
    target = offset = 0;
    content.style.removeProperty("translate");
    masthead.style.removeProperty("clip-path");
    heading.style.removeProperty("translate");
}

function animate(now) {
    const elapsed = Math.max(0, now - lastFrame);
    lastFrame = now;
    // Follow the pull quickly, then let it decay even during trackpad momentum.
    offset += (target - offset) * (1 - Math.exp(-elapsed / 38));
    target *= Math.exp(-elapsed / 200);
    if (target < 0.1 && offset < 0.1) {
        reset();
        return;
    }
    content.style.translate = `0 -${offset}px`;
    // Share the travel with the masthead so the first heading stays below it.
    masthead.style.clipPath = `inset(0 0 ${offset / 2}px)`;
    heading.style.translate = `0 -${offset / 4}px`;
    frame = requestAnimationFrame(animate);
}

function pull(delta) {
    const page = document.scrollingElement;
    if (delta <= 0 || page.scrollHeight - page.clientHeight - page.scrollTop > 1) {
        target = 0;
        return;
    }
    if (reducedMotion.matches) return;

    // Fade small momentum events so a long trackpad tail cannot hold the page up.
    const input = delta * Math.min(1, delta / 10);
    target += (maxPull - target) * (1 - Math.exp(-input / 50));
    if (frame === undefined) {
        lastFrame = performance.now();
        frame = requestAnimationFrame(animate);
    }
}

window.addEventListener("wheel", event => {
    if (event.ctrlKey || event.shiftKey || Math.abs(event.deltaX) > Math.abs(event.deltaY)) return;
    const unit = event.deltaMode === WheelEvent.DOM_DELTA_LINE ? 16 :
        event.deltaMode === WheelEvent.DOM_DELTA_PAGE ? window.innerHeight : 1;
    pull(event.deltaY * unit);
}, { passive: true });

window.addEventListener("touchstart", event => {
    touchY = event.touches[0].clientY;
}, { passive: true });

window.addEventListener("touchmove", event => {
    if (event.touches.length !== 1) return;
    const nextY = event.touches[0].clientY;
    pull(touchY - nextY);
    touchY = nextY;
}, { passive: true });

window.addEventListener("pagehide", reset);
reducedMotion.addEventListener("change", reset);
