(() => {
  const header = document.querySelector(".header");
  const toggle = document.querySelector(".nav-toggle");
  const mobile = document.querySelector(".nav-mobile");

  const onScroll = () => {
    if (!header) return;
    header.classList.toggle("is-solid", window.scrollY > 24);
  };

  window.addEventListener("scroll", onScroll, { passive: true });
  onScroll();

  if (toggle && mobile) {
    toggle.addEventListener("click", () => {
      const open = toggle.getAttribute("aria-expanded") === "true";
      toggle.setAttribute("aria-expanded", String(!open));
      mobile.hidden = open;
    });

    mobile.querySelectorAll("a").forEach((link) => {
      link.addEventListener("click", () => {
        toggle.setAttribute("aria-expanded", "false");
        mobile.hidden = true;
      });
    });
  }

  const targets = document.querySelectorAll(
    ".section__title, .section__text, .villa-card, .amenity, .place, .activity, .tariff, .transfer__card, .transfer__point, .booking, .gallery__item, .nature-slider, .faq details, .cta-band__inner"
  );
  targets.forEach((el) => el.classList.add("reveal"));

  if ("IntersectionObserver" in window) {
    const io = new IntersectionObserver(
      (entries) => {
        entries.forEach((entry) => {
          if (entry.isIntersecting) {
            entry.target.classList.add("is-in");
            io.unobserve(entry.target);
          }
        });
      },
      { threshold: 0.12, rootMargin: "0px 0px -8% 0px" }
    );
    targets.forEach((el) => io.observe(el));
  } else {
    targets.forEach((el) => el.classList.add("is-in"));
  }

  initBooking();
  document.querySelectorAll("[data-photo-slider]").forEach(initPhotoSlider);
})();

function initPhotoSlider(root) {
  const track = root.querySelector(".nature-slider__track");
  const slides = [...root.querySelectorAll(".nature-slider__slide")];
  const prev = root.querySelector(".nature-slider__nav--prev");
  const next = root.querySelector(".nature-slider__nav--next");
  const dotsWrap = root.querySelector(".nature-slider__dots");
  const countEl = root.querySelector("[data-slider-count]");
  if (!track || !slides.length || !dotsWrap) return;

  const dots = slides.map((_, i) => {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "nature-slider__dot";
    btn.setAttribute("aria-label", `Фото ${i + 1}`);
    btn.addEventListener("click", () => goTo(i));
    dotsWrap.appendChild(btn);
    return btn;
  });

  let index = 0;
  let ticking = false;

  function clamp(i) {
    return Math.max(0, Math.min(slides.length - 1, i));
  }

  function goTo(i, behavior = "smooth") {
    index = clamp(i);
    const left = slides[index].offsetLeft;
    track.scrollTo({ left, behavior });
    syncUI();
  }

  function syncUI() {
    dots.forEach((dot, i) => dot.classList.toggle("is-active", i === index));
    if (countEl) countEl.textContent = `${index + 1} / ${slides.length}`;
    if (prev) prev.disabled = index === 0;
    if (next) next.disabled = index === slides.length - 1;
  }

  function nearestIndex() {
    const left = track.scrollLeft;
    let best = 0;
    let bestDist = Infinity;
    slides.forEach((slide, i) => {
      const dist = Math.abs(slide.offsetLeft - left);
      if (dist < bestDist) {
        bestDist = dist;
        best = i;
      }
    });
    return best;
  }

  prev.addEventListener("click", (event) => {
    event.preventDefault();
    goTo(index - 1);
  });
  next.addEventListener("click", (event) => {
    event.preventDefault();
    goTo(index + 1);
  });

  track.addEventListener(
    "scroll",
    () => {
      if (ticking) return;
      ticking = true;
      requestAnimationFrame(() => {
        index = nearestIndex();
        syncUI();
        ticking = false;
      });
    },
    { passive: true }
  );

  track.addEventListener("keydown", (event) => {
    if (event.key === "ArrowLeft") {
      event.preventDefault();
      goTo(index - 1);
    }
    if (event.key === "ArrowRight") {
      event.preventDefault();
      goTo(index + 1);
    }
  });

  window.addEventListener("resize", () => goTo(index, "auto"));
  goTo(0, "auto");
}

function initBooking() {
  const form = document.getElementById("booking-form");
  if (!form) return;

  const checkin = document.getElementById("checkin");
  const checkout = document.getElementById("checkout");
  const guests = document.getElementById("guests");
  const guestName = document.getElementById("guest-name");
  const guestPhone = document.getElementById("guest-phone");
  const transfer = document.getElementById("need-transfer");
  const bookTg = document.getElementById("book-tg");
  const bookWa = document.getElementById("book-wa");
  const hint = document.getElementById("booking-hint");

  const sumDays = document.getElementById("sum-days");
  const sumRate = document.getElementById("sum-rate");
  const sumRent = document.getElementById("sum-rent");
  const sumTransfer = document.getElementById("sum-transfer");
  const sumTotal = document.getElementById("sum-total");

  const TRANSFER_PRICE = 12000;
  const TG_USER = "villa-ladoga";
  const WA_PHONE = "79218484448";

  const today = new Date();
  today.setHours(0, 0, 0, 0);
  checkin.min = toInputDate(today);

  let quote = null;

  function ratePerDay(days) {
    if (days >= 4) return 20000;
    if (days === 3) return 21000;
    if (days === 2) return 23000;
    return 26000;
  }

  function toInputDate(date) {
    const y = date.getFullYear();
    const m = String(date.getMonth() + 1).padStart(2, "0");
    const d = String(date.getDate()).padStart(2, "0");
    return `${y}-${m}-${d}`;
  }

  function parseDate(value) {
    if (!value) return null;
    const [y, m, d] = value.split("-").map(Number);
    const date = new Date(y, m - 1, d);
    date.setHours(0, 0, 0, 0);
    return date;
  }

  function formatDateRu(date) {
    return date.toLocaleDateString("ru-RU", {
      day: "numeric",
      month: "long",
      year: "numeric",
    });
  }

  function formatMoney(n) {
    return `${n.toLocaleString("ru-RU")} ₽`;
  }

  function daysLabel(n) {
    if (n === 1) return "1 сутки";
    if (n >= 2 && n <= 4) return `${n} суток`;
    return `${n} суток`;
  }

  function dayDiff(a, b) {
    return Math.round((b - a) / 86400000);
  }

  function buildMessage(q) {
    const lines = [
      "Заявка на бронирование Villa Ladoga",
      "",
      `Заезд: ${formatDateRu(q.checkin)}`,
      `Выезд: ${formatDateRu(q.checkout)}`,
      `Длительность: ${daysLabel(q.days)}`,
      `Гостей: ${q.guests}`,
      "",
      `Цена за сутки: ${formatMoney(q.rate)}`,
      `Аренда: ${formatMoney(q.rent)}`,
      `Трансфер: ${q.transferOn ? `${formatMoney(TRANSFER_PRICE)} (до 5 чел., старт Раухала)` : "не нужен"}`,
      `Итого: ${formatMoney(q.total)}`,
    ];
    if (q.name) lines.push("", `Имя: ${q.name}`);
    if (q.phone) lines.push(`Телефон: ${q.phone}`);
    return lines.join("\n");
  }

  function resetSummary(message, isError = false) {
    quote = null;
    sumDays.textContent = "—";
    sumRate.textContent = "—";
    sumRent.textContent = "—";
    sumTransfer.textContent = "—";
    sumTotal.textContent = "—";
    hint.textContent = message;
    hint.classList.toggle("is-error", isError);
    bookTg.disabled = true;
    bookWa.href = `https://wa.me/${WA_PHONE}`;
  }

  function isBusyDate(date) {
    if (!date || !window.__villaIsBusy) return false;
    return window.__villaIsBusy(date);
  }

  function rangeHasBusyDates(a, b) {
    if (!a || !b || !window.__villaRangeHasBusy) return false;
    return window.__villaRangeHasBusy(a, b);
  }

  function update() {
    const inDate = parseDate(checkin.value);
    const outDate = parseDate(checkout.value);

    if (inDate) {
      const next = new Date(inDate);
      next.setDate(next.getDate() + 1);
      checkout.min = toInputDate(next);
    }

    if (!inDate || !outDate) {
      resetSummary("Выберите даты заезда и выезда");
      return;
    }

    if (outDate <= inDate) {
      resetSummary("Дата выезда должна быть позже заезда", true);
      return;
    }

    if (isBusyDate(inDate) || isBusyDate(outDate) || rangeHasBusyDates(inDate, outDate)) {
      resetSummary("В выбранных датах есть занятые сутки — посмотрите календарь (красные дни) или уточните в Telegram", true);
      return;
    }

    const days = dayDiff(inDate, outDate);
    if (days < 1) {
      resetSummary("Выберите корректные даты", true);
      return;
    }

    const rate = ratePerDay(days);
    const rent = rate * days;
    const transferOn = Boolean(transfer && transfer.checked);
    const transferCost = transferOn ? TRANSFER_PRICE : 0;
    const total = rent + transferCost;
    const guestCount = Math.max(1, Number(guests.value) || 1);

    quote = {
      checkin: inDate,
      checkout: outDate,
      days,
      rate,
      rent,
      transferOn,
      total,
      guests: guestCount,
      name: (guestName.value || "").trim(),
      phone: (guestPhone.value || "").trim(),
    };

    sumDays.textContent = daysLabel(days);
    sumRate.textContent = formatMoney(rate);
    sumRent.textContent = formatMoney(rent);
    sumTransfer.textContent = transferOn ? formatMoney(TRANSFER_PRICE) : "0 ₽";
    sumTotal.textContent = formatMoney(total);
    hint.textContent =
      transferOn && guestCount > 5
        ? "Трансфер 12 000 ₽ — до 5 человек; для большей компании уточним отдельно"
        : "Заявка отправится в Telegram с этими датами и суммой";
    hint.classList.remove("is-error");
    bookTg.disabled = false;

    const msg = encodeURIComponent(buildMessage(quote));
    bookWa.href = `https://wa.me/${WA_PHONE}?text=${msg}`;
  }

  [checkin, checkout, guests, transfer, guestName, guestPhone].forEach((el) => {
    el.addEventListener("input", () => {
      update();
      if (window.__villaAvailRender) window.__villaAvailRender();
    });
    el.addEventListener("change", () => {
      update();
      if (window.__villaAvailRender) window.__villaAvailRender();
    });
  });

  form.addEventListener("submit", (event) => {
    event.preventDefault();
    update();
    if (!quote) return;

    quote.name = (guestName.value || "").trim();
    quote.phone = (guestPhone.value || "").trim();
    quote.guests = Math.max(1, Number(guests.value) || 1);

    const msg = encodeURIComponent(buildMessage(quote));
    window.open(`https://t.me/${TG_USER}?text=${msg}`, "_blank", "noopener");
  });

  initAvailabilityCalendar({
    today,
    toInputDate,
    parseDate,
    formatDateRu,
    checkin,
    checkout,
    onDatesChange: update,
    tgUser: TG_USER,
  });

  update();
}

function initAvailabilityCalendar(opts) {
  const top = {
    toggle: document.getElementById("avail-toggle"),
    panel: document.getElementById("avail-panel"),
    grid: document.getElementById("avail-grid"),
    title: document.getElementById("avail-title"),
    note: document.getElementById("avail-note"),
    askTg: document.getElementById("avail-ask-tg"),
    prev: document.getElementById("avail-prev"),
    next: document.getElementById("avail-next"),
    openLabel: "Посмотреть свободные даты",
    closeLabel: "Скрыть календарь",
    busyClass: "avail__day--busy",
  };
  const field = {
    toggle: document.getElementById("field-avail-toggle"),
    panel: document.getElementById("field-avail-panel"),
    grid: document.getElementById("field-avail-grid"),
    title: document.getElementById("field-avail-title"),
    note: document.getElementById("field-avail-note"),
    askTg: null,
    prev: document.getElementById("field-avail-prev"),
    next: document.getElementById("field-avail-next"),
    openLabel: "Выбрать даты в календаре",
    closeLabel: "Скрыть календарь",
    busyClass: "avail__day--busy-muted",
  };
  if (!top.toggle || !top.panel || !top.grid) return;

  let busyRanges = [];
  let view = new Date(opts.today.getFullYear(), opts.today.getMonth(), 1);
  let pickStep = "in";

  function setOpen(ui, open, forDate) {
    if (!ui.panel || !ui.toggle) return;
    ui.panel.hidden = !open;
    ui.toggle.setAttribute("aria-expanded", String(open));
    ui.toggle.textContent = open ? ui.closeLabel : ui.openLabel;
    if (open && forDate) {
      view = new Date(forDate.getFullYear(), forDate.getMonth(), 1);
    }
    if (open) renderAll();
  }

  function wireToggle(ui) {
    if (!ui.toggle || !ui.panel) return;
    ui.toggle.addEventListener("click", () => {
      setOpen(ui, ui.panel.hidden);
    });
  }

  function wireNav(ui) {
    if (ui.prev) {
      ui.prev.addEventListener("click", () => {
        view = new Date(view.getFullYear(), view.getMonth() - 1, 1);
        renderAll();
      });
    }
    if (ui.next) {
      ui.next.addEventListener("click", () => {
        view = new Date(view.getFullYear(), view.getMonth() + 1, 1);
        renderAll();
      });
    }
  }

  wireToggle(top);
  wireToggle(field);
  wireNav(top);
  wireNav(field);

  // У полей дат — календарь рядом (старый стиль), верхний не трогаем
  function showFieldCalendar(forDate) {
    setOpen(field, true, forDate);
  }
  function onDateFieldFocus() {
    const d = opts.parseDate(opts.checkin.value) || opts.parseDate(opts.checkout.value) || opts.today;
    showFieldCalendar(d);
  }
  opts.checkin.addEventListener("focus", onDateFieldFocus);
  opts.checkout.addEventListener("focus", onDateFieldFocus);
  opts.checkin.addEventListener("change", () => {
    const d = opts.parseDate(opts.checkin.value);
    if (d) showFieldCalendar(d);
    else renderAll();
  });
  opts.checkout.addEventListener("change", () => {
    const d = opts.parseDate(opts.checkout.value) || opts.parseDate(opts.checkin.value);
    if (d) showFieldCalendar(d);
    else renderAll();
  });

  function isBusy(date) {
    const t = date.getTime();
    return busyRanges.some((r) => t >= r.from.getTime() && t <= r.to.getTime());
  }

  function rangeHasBusy(a, b) {
    const cur = new Date(a);
    while (cur < b) {
      if (isBusy(cur)) return true;
      cur.setDate(cur.getDate() + 1);
    }
    return false;
  }

  window.__villaIsBusy = isBusy;
  window.__villaRangeHasBusy = rangeHasBusy;

  function syncAskLink() {
    if (!top.askTg) return;
    const inDate = opts.parseDate(opts.checkin.value);
    const outDate = opts.parseDate(opts.checkout.value);
    let text = "Здравствуйте! Подскажите свободные даты для Villa Ladoga.";
    if (inDate && outDate) {
      text = `Здравствуйте! Хотим уточнить доступность Villa Ladoga: заезд ${opts.formatDateRu(inDate)}, выезд ${opts.formatDateRu(outDate)}.`;
    } else if (inDate) {
      text = `Здравствуйте! Интересует заезд ${opts.formatDateRu(inDate)}. Какие ближайшие свободные даты?`;
    }
    top.askTg.href = `https://t.me/${opts.tgUser}?text=${encodeURIComponent(text)}`;
  }

  function renderInto(ui) {
    if (!ui.grid || !ui.title) return;
    const year = view.getFullYear();
    const month = view.getMonth();
    ui.title.textContent = view.toLocaleDateString("ru-RU", { month: "long", year: "numeric" });

    const first = new Date(year, month, 1);
    const startPad = (first.getDay() + 6) % 7;
    const daysInMonth = new Date(year, month + 1, 0).getDate();
    const inDate = opts.parseDate(opts.checkin.value);
    const outDate = opts.parseDate(opts.checkout.value);

    ui.grid.innerHTML = "";
    for (let i = 0; i < startPad; i++) {
      const empty = document.createElement("span");
      empty.className = "avail__day avail__day--empty";
      ui.grid.appendChild(empty);
    }

    for (let day = 1; day <= daysInMonth; day++) {
      const date = new Date(year, month, day);
      date.setHours(0, 0, 0, 0);
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "avail__day";
      btn.textContent = String(day);
      btn.dataset.date = opts.toInputDate(date);

      const past = date < opts.today;
      const busy = isBusy(date);
      if (past || busy) {
        btn.classList.add(busy ? ui.busyClass : "avail__day--past");
        btn.disabled = true;
      } else {
        btn.classList.add("avail__day--free");
      }

      if (inDate && date.getTime() === inDate.getTime()) btn.classList.add("avail__day--start");
      if (outDate && date.getTime() === outDate.getTime()) btn.classList.add("avail__day--end");
      if (inDate && outDate && date > inDate && date < outDate) btn.classList.add("avail__day--inrange");

      btn.addEventListener("click", () => onPick(date, ui));
      ui.grid.appendChild(btn);
    }

    if (!ui.note) return;
    if (inDate && outDate) {
      ui.note.textContent = rangeHasBusy(inDate, outDate)
        ? "В выбранном периоде есть занятые даты — сдвиньте выезд или уточните в Telegram."
        : ui.askTg
          ? `Выбрано: ${opts.formatDateRu(inDate)} — ${opts.formatDateRu(outDate)}. Можно бронировать ниже.`
          : `Выбрано: ${opts.formatDateRu(inDate)} — ${opts.formatDateRu(outDate)}.`;
    } else if (inDate) {
      ui.note.textContent = `Заезд: ${opts.formatDateRu(inDate)}. Теперь выберите дату выезда.`;
    } else {
      ui.note.textContent = ui.askTg
        ? "Нажмите дату заезда, затем дату выезда. Финальное подтверждение — в Telegram."
        : "Нажмите дату заезда, затем дату выезда.";
    }
  }

  function renderAll() {
    renderInto(top);
    renderInto(field);
    syncAskLink();
  }

  function onPick(date, ui) {
    const value = opts.toInputDate(date);
    if (pickStep === "in" || !opts.checkin.value || (opts.checkin.value && opts.checkout.value)) {
      opts.checkin.value = value;
      opts.checkout.value = "";
      pickStep = "out";
    } else {
      const inDate = opts.parseDate(opts.checkin.value);
      if (date <= inDate) {
        opts.checkin.value = value;
        opts.checkout.value = "";
        pickStep = "out";
      } else if (rangeHasBusy(inDate, date)) {
        if (ui.note) ui.note.textContent = "Между этими датами есть занятые сутки. Выберите другой период.";
        return;
      } else {
        opts.checkout.value = value;
        pickStep = "in";
      }
    }
    opts.onDatesChange();
    renderAll();
  }

  window.__villaAvailRender = renderAll;

  fetch("availability.json", { cache: "no-store" })
    .then((r) => (r.ok ? r.json() : { busy: [] }))
    .then((data) => {
      busyRanges = (data.busy || [])
        .map((item) => {
          const from = opts.parseDate(item.from);
          const to = opts.parseDate(item.to);
          if (!from || !to || to < from) return null;
          return { from, to };
        })
        .filter(Boolean);
      renderAll();
    })
    .catch(() => {
      busyRanges = [];
      renderAll();
    });
}
