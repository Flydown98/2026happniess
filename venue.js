(() => {
  const detail = document.getElementById("entrance-detail");
  if (!detail?.showModal) return; // Keep the original direct links on older browsers.
  const plan = document.querySelector(".venue-plan");
  const large = document.getElementById("large-plan");
  const scroll = large.querySelector(".plan-scroll");
  const zoom = scroll.querySelector(".venue-plan");
  zoom.append(plan.querySelector("img").cloneNode());
  for (const trigger of [plan.querySelector("a"), document.querySelector(".map-expand")]) {
    trigger.addEventListener("click", event => {
      event.preventDefault();
      large.showModal();
      scroll.scrollLeft = (scroll.scrollWidth - scroll.clientWidth) / 2;
      scroll.scrollTop = scroll.scrollHeight * 0.66 - scroll.clientHeight / 2;
    });
  }
  const street = detail.querySelector(".street-link");
  document.getElementById("map-help").hidden = false;
  for (const link of document.querySelectorAll(".entrances a[data-floor]")) {
    const {floor, guide} = link.dataset;
    const label = link.querySelector("b").textContent;
    const pin = document.createElement("button");
    pin.type = "button";
    pin.dataset.floor = floor;
    pin.textContent = floor === "2" ? "2층 정면" : "1층 입구";
    pin.setAttribute("aria-label", label + " 확대 보기");
    plan.append(pin);
    const largePin = pin.cloneNode(true);
    zoom.append(largePin);
    link.querySelector("strong").textContent = "확대 · 거리뷰";
    for (const control of [link, pin, largePin]) {
      control.setAttribute("aria-haspopup", "dialog");
      control.setAttribute("aria-controls", detail.id);
      control.addEventListener("click", event => {
        event.preventDefault();
        detail.dataset.floor = floor;
        detail.querySelector("h2").textContent = label;
        detail.querySelector("p").textContent = guide;
        street.href = link.href;
        street.textContent = floor + "층 입구 네이버 거리뷰 열기 ↗";
        detail.showModal();
        detail.scrollTop = 0;
      });
    }
  }
  detail.addEventListener("click", event => {
    if (event.target !== detail) return;
    const rect = detail.getBoundingClientRect();
    if (event.clientX < rect.left || event.clientX > rect.right ||
        event.clientY < rect.top || event.clientY > rect.bottom) detail.close();
  });
})();
