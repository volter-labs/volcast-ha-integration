/**
 * Volcast Forecast Card — prognoza produkcji na dashboardzie HA.
 *
 * Dostarczana RAZEM z integracją i rejestrowana automatycznie: użytkownik wybiera ją z listy kart,
 * bez YAML-a i bez wgrywania plików. Paleta i układ takie same jak w karcie planu i w aplikacji.
 *
 * SKĄD DANE (dwie encje integracji, znajdowane automatycznie):
 *   - `energy_today`: prognoza godzinowa, kolejne dni, uzysk dnia i zmierzone godziny (`actual_hourly`),
 *   - `api_status`: stan konta, źródło produkcji i ostatnia godzina zapisana do kalibracji.
 *
 * ZASADA: brak danych nigdy nie wygląda jak zero. Kafel bez wartości ma kreskę, a miniona godzina bez
 * pomiaru dostaje osobne oznaczenie zamiast pustego miejsca.
 */

const PALETA = {
  canvas: '#0B1120',
  surface: '#111827',
  border: 'rgba(255,255,255,0.06)',
  borderMid: 'rgba(255,255,255,0.10)',
  primary: '#34D399',
  primaryBright: '#6EE7B7',
  violet: '#A78BFA',
  amber: '#FBBF24',
  sky: '#60A5FA',
  textPrimary: '#F9FAFB',
  textSecondary: '#9CA3AF',
  textMuted: '#8B93A1',
};

/** Teksty karty. Język z `hass.language` (`pl*`, `de*`; wszystko inne — angielski). */
const I18N = {
  pl: {
    title: 'Prognoza na dziś',
    today: 'Dziś', done: 'Zrobione', peak: 'Szczyt', tomorrow: 'Jutro',
    production: 'Produkcja', forecast: 'Prognoza', ahead: 'Oczekiwane', gap: 'Brak pomiaru',
    next_days: 'Następne dni',
    cal_on: 'Kalibracja włączona', cal_waiting: 'Czeka na produkcję',
    premium: 'Wymaga Premium', offline: 'Brak połączenia', stale: 'Prognoza nieaktualna',
    no_forecast: 'Brak prognozy', dark_day: 'Dziś bez produkcji',
    no_entity: 'Nie znaleziono prognozy Volcast', set_entity: 'Wskaż ją w konfiguracji karty:',
    source_ha: 'Produkcja z Home Assistant', source_cloud: 'Produkcja z chmury falownika',
    source_manual: 'Produkcja wpisywana ręcznie', until: 'do',
    card_description: 'Dzisiejsza prognoza na tle produkcji i kolejne dni.',
  },
  en: {
    title: 'Today\u2019s forecast',
    today: 'Today', done: 'Produced', peak: 'Peak', tomorrow: 'Tomorrow',
    production: 'Production', forecast: 'Forecast', ahead: 'Expected', gap: 'No reading',
    next_days: 'Next days',
    cal_on: 'Calibration on', cal_waiting: 'Waiting for production',
    premium: 'Premium required', offline: 'No connection', stale: 'Forecast out of date',
    no_forecast: 'No forecast', dark_day: 'No production expected today',
    no_entity: 'Volcast forecast not found', set_entity: 'Set it in the card configuration:',
    source_ha: 'Production from Home Assistant', source_cloud: 'Production from the inverter cloud',
    source_manual: 'Production entered by hand', until: 'until',
    card_description: 'Today\u2019s solar forecast against real production, plus the next days.',
  },
  de: {
    title: 'Prognose für heute',
    today: 'Heute', done: 'Erzeugt', peak: 'Spitze', tomorrow: 'Morgen',
    production: 'Erzeugung', forecast: 'Prognose', ahead: 'Erwartet', gap: 'Keine Messung',
    next_days: 'Nächste Tage',
    cal_on: 'Kalibrierung aktiv', cal_waiting: 'Wartet auf Erzeugung',
    premium: 'Premium erforderlich', offline: 'Keine Verbindung', stale: 'Prognose veraltet',
    no_forecast: 'Keine Prognose', dark_day: 'Heute keine Erzeugung erwartet',
    no_entity: 'Volcast-Prognose nicht gefunden', set_entity: 'In der Kartenkonfiguration angeben:',
    source_ha: 'Erzeugung aus Home Assistant', source_cloud: 'Erzeugung aus der Wechselrichter-Cloud',
    source_manual: 'Erzeugung von Hand eingetragen', until: 'bis',
    card_description: 'Heutige Prognose im Vergleich zur Erzeugung und die nächsten Tage.',
  },
};

/** Kolejny język = jeden słownik w `I18N` + jeden wpis tutaj. */
const LOKALE = { pl: 'pl-PL', de: 'de-DE', en: 'en-GB' };
const jezyk = (hass) => {
  const kod = (hass && hass.language || '').toLowerCase();
  return Object.keys(I18N).find((j) => j !== 'en' && (kod === j || kod.startsWith(j + '-'))) || 'en';
};

const esc = (s) => String(s).replace(/[&<>"]/g, (z) =>
  ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[z]));

/** Liczba albo null. `null`, pusty napis i `true` to brak danych, nie zero ani jeden. */
const liczba = (v) => {
  if (typeof v === 'string' ? v.trim() === '' : typeof v !== 'number') return null;
  const n = Number(v);
  return Number.isFinite(n) ? n : null;
};

const dwie = (h) => String(h).padStart(2, '0');
const lista = (v) => (Array.isArray(v) ? v.filter((e) => e && typeof e === 'object') : []);

const GODZINA_MS = 3600 * 1000;
const DOBA_MS = 24 * GODZINA_MS;
/** Serwer przelicza prognozę kilka razy na dobę; po tylu godzinach coś jest nie tak. */
const NIEAKTUALNA_PO_MS = 12 * GODZINA_MS;
/** Kalibracja „działa”, gdy ostatnia zapisana godzina zaczęła się nie dawniej niż tyle temu. */
const KALIBRACJA_MS = 48 * GODZINA_MS;
/** Pomiar godziny przychodzi z opóźnieniem — tak młodą godzinę bez pomiaru pokazujemy jeszcze jako oczekiwaną. */
const OPOZNIENIE_GODZIN = 2;
/** O świcie i zmierzchu produkcja bywa zerowa i nikt jej nie zgłasza, więc brak pomiaru oznaczamy na wykresie
 *  dopiero od tej części szczytu dnia. */
const PROG_BRAKU = 0.05;

/** Encje karty: prognoza na dziś i stan konta z tego samego urządzenia (wpisu integracji).
 *  Kilka kont = pierwsze alfabetycznie albo to wskazane w konfiguracji (`entity`). */
function znajdzEncje(hass, wskazana) {
  const wpisy = Object.values((hass && hass.entities) || {}).filter((e) => e && e.platform === 'volcast');
  const id = (e) => e && e.entity_id;
  const dzis = wskazana || id(wpisy.filter((e) => e.translation_key === 'energy_today')
    .sort((a, b) => (a.entity_id < b.entity_id ? -1 : 1))[0]) || null;
  const urzadzenie = (wpisy.find((e) => e.entity_id === dzis) || {}).device_id;
  const stan = id(wpisy.find((e) => e.translation_key === 'api_status' && e.device_id === urzadzenie)) || null;
  return { dzis, stan };
}

/** Chwila `teraz` jako zegar ścienny instalacji (ISO bez strefy) albo null bez godzin w atrybutach.
 *  Przesunięcie z OSTATNIEJ godziny doby: w dniu zmiany czasu pierwsza ma jeszcze stare. */
function czasInstalacji(a, teraz) {
  const godziny = lista(a.detailedHourly);
  const m = /([+-])(\d\d):(\d\d)$/.exec(godziny.length ? String(godziny[godziny.length - 1].period_start) : '');
  if (!m) return null;
  const minuty = (m[1] === '-' ? -1 : 1) * (Number(m[2]) * 60 + Number(m[3]));
  return new Date(teraz + minuty * 60000).toISOString().slice(0, 19);
}

/** Czy uzysk w atrybutach dotyczy dnia z `date`. Serwer liczy go dla pierwszego dnia prognozy, a `date` ustala HA
 *  przy zapisie stanu — po północy bez łączności uzysk byłby z wczoraj. */
const uzyskZDzis = (a) => (lista(a.forecast)[0] || {}).date === a.date;

/** Godziny doby z prognozą, pomiarem i rodzajem: `pomiar`, `brak` (powinien być, a go nie ma), `przed` (oczekiwana)
 *  albo `puste`. `auto` = produkcja konta przychodzi sama, więc brak pomiaru jest czymś, o czym warto powiedzieć.
 *
 *  „Teraz” porównujemy jako chwilę (`period_start` ma przesunięcie strefy instalacji), a podpis godziny
 *  bierzemy z zapisu, więc strefa przeglądarki nie ma wpływu na kartę. */
function godzinyDnia(a, teraz, auto) {
  const zmierzone = new Map(lista(uzyskZDzis(a) ? a.actual_hourly : null)
    .map((e) => [liczba(e.hour), liczba(e.kwh)])
    .filter(([h, v]) => h !== null && v !== null));
  const ostatniPomiar = Math.max(-1, ...zmierzone.keys());
  // Uzysk dnia bez rozpisania na godziny (starszy serwer): nie wiemy, której godziny brakuje, więc nie zgadujemy.
  const bezGodzin = !zmierzone.size && uzyskZDzis(a) && liczba(a.actual_so_far_kwh) > 0;
  const czekamy = !bezGodzin && (auto || zmierzone.size > 0);
  const godziny = lista(a.detailedHourly).map((e) => {
    const start = Date.parse(e.period_start);
    const h = Number(String(e.period_start).slice(11, 13));
    if (Number.isNaN(start) || Number.isNaN(h)) return null;
    const pomiar = zmierzone.has(h) ? Math.max(0, zmierzone.get(h)) : null;
    const wiek = Math.floor((teraz - start) / GODZINA_MS);          // 0 = godzina w toku, ujemny = przyszłość
    const spozniona = czekamy && wiek <= OPOZNIENIE_GODZIN && h > ostatniPomiar;
    let rodzaj = czekamy ? 'brak' : 'puste';
    if (pomiar !== null) rodzaj = 'pomiar';
    else if (wiek <= 0 || spozniona) rodzaj = 'przed';
    return { h, prognoza: Math.max(0, liczba(e.energy_kwh) || 0), pomiar, rodzaj };
  }).filter(Boolean);
  const prog = PROG_BRAKU * Math.max(0, ...godziny.map((g) => g.prognoza));
  for (const g of godziny) if (g.rodzaj === 'brak' && g.prognoza <= prog) g.rodzaj = 'puste';
  return godziny;
}

/** Wycinek doby do pokazania: od godziny przed pierwszą produkcją do godziny po ostatniej. */
function zakres(godziny) {
  const zDanymi = godziny.map((g, i) => (g.prognoza > 0 || g.pomiar > 0 ? i : -1)).filter((i) => i >= 0);
  if (!zDanymi.length) return [];
  return godziny.slice(Math.max(0, zDanymi[0] - 1), zDanymi[zDanymi.length - 1] + 2);
}

/** Kolejne dni z sumą dnia; dni bez liczby pomijamy. */
function nastepneDni(a) {
  return lista(a.forecast)
    .filter((d) => /^\d{4}-\d\d-\d\d$/.test(d.date) && d.date > a.date)
    .map((d) => ({ data: d.date, kwh: liczba(d.energy_kwh) }))
    .filter((d) => d.kwh !== null)
    .slice(0, 6);
}

const dniMiedzy = (od, doDnia) => Math.round((Date.parse(doDnia) - Date.parse(od)) / DOBA_MS);

/** Znacznik w nagłówku: klucz tekstu i czy to stan „wszystko działa”. Bez encji stanu — brak znacznika.
 *  `prognoza` = atrybuty encji `energy_today`. */
function znacznik(st, prognoza, teraz) {
  if (!st || st.state === 'unknown') return null;
  if (st.state === 'Premium required') return { klucz: 'premium', ok: false };
  if (st.state !== 'Active') return { klucz: 'offline', ok: false };
  const a = st.attributes || {};
  const zegar = czasInstalacji(prognoza, teraz);
  // Druga połowa warunku: minęła północ, a encja wciąż opisuje wczorajszy dzień.
  if (teraz - Date.parse(a.generated_at) > NIEAKTUALNA_PO_MS || (zegar && zegar.slice(0, 10) > prognoza.date)) {
    return { klucz: 'stale', ok: false };
  }
  if (!zegar) return null;                       // bez godzin prognozy nie znamy czasu instalacji ani wieku pomiaru
  const o = a.last_production_hour;
  const wiek = o ? Date.parse(zegar + 'Z') - Date.parse(o.date + 'T' + dwie(o.hour) + ':00:00Z') : NaN;
  return wiek <= KALIBRACJA_MS ? { klucz: 'cal_on', ok: true } : { klucz: 'cal_waiting', ok: false };
}

/** Skąd przychodzi produkcja (`production_source` z serwera); nieznane źródło = brak podpisu. */
function kluczZrodla(a) {
  if (a.production_source === 'ha_plugin') return 'source_ha';
  if (a.production_source === 'telemetry') {
    return String(a.production_source_detail || '').startsWith('cloud:') ? 'source_cloud' : 'source_ha';
  }
  return a.production_source === 'manual' ? 'source_manual' : null;
}

/** Gładka krzywa przez środki godzin; punkty kontrolne nie schodzą poniżej osi. */
function krzywa(punkty, dol) {
  const f = (v) => v.toFixed(1);
  let d = 'M' + f(punkty[0][0]) + ' ' + f(punkty[0][1]);
  for (let i = 0; i < punkty.length - 1; i += 1) {
    const a = punkty[Math.max(0, i - 1)];
    const b = punkty[i];
    const c = punkty[i + 1];
    const e = punkty[Math.min(punkty.length - 1, i + 2)];
    d += ' C' + f(b[0] + (c[0] - a[0]) / 6) + ' ' + f(Math.min(dol, b[1] + (c[1] - a[1]) / 6))
      + ' ' + f(c[0] - (e[0] - b[0]) / 6) + ' ' + f(Math.min(dol, c[1] - (e[1] - b[1]) / 6))
      + ' ' + f(c[0]) + ' ' + f(c[1]);
  }
  return d;
}

class VolcastForecastCard extends HTMLElement {
  static getStubConfig() {
    return {};
  }

  // Bez wyjątków: podgląd w wyborze kart HA buduje kartę bez `hass` i bez konfiguracji.
  setConfig(config) {
    this._config = config || {};
    if (!this.shadowRoot) this.attachShadow({ mode: 'open' });
    this._odcisk = null;
    this._render();
  }

  getCardSize() { return 7; }

  /** HA ustawia `hass` przy każdej zmianie dowolnej encji w domu — rysujemy tylko, gdy zmieniło się coś naszego
   *  albo minęło 5 minut (przesuwa się „teraz”). */
  set hass(hass) {
    this._hass = hass;
    const { dzis, stan } = znajdzEncje(hass, this._config && this._config.entity);
    const stany = (hass && hass.states) || {};
    const odcisk = [stany[dzis], stany[stan], jezyk(hass), Math.floor(Date.now() / 300000)];
    if (this._odcisk && odcisk.every((v, i) => v === this._odcisk[i])) return;
    this._odcisk = odcisk;
    this._render();
  }

  _t(klucz) {
    return I18N[jezyk(this._hass)][klucz];
  }

  _n(v, miejsca) {
    return v === null ? '—' : v.toLocaleString(LOKALE[jezyk(this._hass)],
      { minimumFractionDigits: miejsca, maximumFractionDigits: miejsca });
  }

  _render() {
    if (!this.shadowRoot || !this._config) return;
    this.shadowRoot.innerHTML = STYL + '<div class="karta">' + this._tresc(Date.now()) + '</div>';
  }

  _tresc(teraz) {
    const stany = (this._hass && this._hass.states) || {};
    const encje = znajdzEncje(this._hass, this._config.entity);
    const st = stany[encje.dzis];
    if (!st) {
      return this._naglowek(null) + '<div class="pusto">' + esc(this._t('no_entity')) + '<br>'
        + esc(this._t('set_entity')) + ' <code>entity: ' + esc(this._config.entity || 'sensor.…') + '</code></div>';
    }
    const a = st.attributes || {};
    const stan = stany[encje.stan];
    const stanAtr = (stan && stan.attributes) || {};
    const naglowek = this._naglowek(znacznik(stan, a, teraz));
    const suma = lista(a.forecast).find((d) => d.date === a.date);
    const dni = nastepneDni(a);
    if (!suma && !dni.length) return naglowek + '<div class="pusto">' + esc(this._t('no_forecast')) + '</div>';

    const auto = ['ha_plugin', 'telemetry'].includes(stanAtr.production_source);
    const godziny = godzinyDnia(a, teraz, auto);
    const pokazane = zakres(godziny);
    // Dzień bez słońca to też prognoza: kafle, kolejne dni i stopka zostają, znika tylko wykres.
    const wykres = pokazane.length ? this._wykres(pokazane) + this._legenda(pokazane)
      : '<div class="pusto">' + esc(this._t(godziny.length ? 'dark_day' : 'no_forecast')) + '</div>';
    return naglowek + this._kafle(suma, a, dni) + wykres + this._dni(dni) + this._stopka(stanAtr, a.date);
  }

  _naglowek(z) {
    return '<div class="head"><div class="nazwa"><span class="kropka ' + (z && z.ok ? 'on' : 'off') + '"></span>'
      + '<span class="tytul">' + esc(this._t('title')) + '</span></div>'
      + (z ? '<span class="pigulka ' + (z.ok ? 'on' : 'off') + '">' + esc(this._t(z.klucz)) + '</span>' : '')
      + '</div>';
  }

  /** Suma dnia z listy dni, nie ze stanu encji: stan liczy się przy odebraniu odpowiedzi, więc po północy
   *  bez łączności byłby wczorajszy. */
  _kafle(suma, a, dni) {
    const jutro = dni.find((d) => dniMiedzy(a.date, d.data) === 1);
    const kafel = (klucz, v, jedn, kolor) => '<div class="kafel"><span class="et">' + esc(this._t(klucz)) + '</span>'
      + '<b style="color:' + (v === null ? PALETA.textMuted : kolor) + '">' + this._n(v, 1)
      + (v === null ? '' : '<i>' + jedn + '</i>') + '</b></div>';
    return '<div class="kafle">'
      + kafel('today', suma ? liczba(suma.energy_kwh) : null, 'kWh', PALETA.primaryBright)
      + kafel('done', uzyskZDzis(a) ? liczba(a.actual_so_far_kwh) : null, 'kWh', PALETA.amber)
      + kafel('peak', liczba(a.peak_power_kw), 'kW', PALETA.violet)
      + kafel('tomorrow', jutro ? jutro.kwh : null, 'kWh', PALETA.sky)
      + '</div>';
  }

  /** Słupki i podpisy w HTML, linia w SVG: rozciągnięty SVG deformowałby pismo i zaokrąglenia słupków. */
  _wykres(godziny) {
    const n = godziny.length;
    const maks = Math.max(...godziny.map((g) => Math.max(g.prognoza, g.pomiar || 0))) * 1.1;
    const proc = (v) => (v / maks * 100).toFixed(1);
    const kolumny = godziny.map((g) => {
      const opis = [
        dwie(g.h) + ':00–' + dwie((g.h + 1) % 24) + ':00',
        this._t('forecast') + ' ' + this._n(g.prognoza, 2) + ' kWh',
        g.pomiar !== null ? this._t('production') + ' ' + this._n(g.pomiar, 2) + ' kWh' : null,
        g.rodzaj === 'brak' ? this._t('gap') : null,
      ].filter(Boolean).join(' · ');
      let slupek = '';
      if (g.rodzaj === 'pomiar') slupek = '<i class="slupek prod" style="height:' + proc(g.pomiar) + '%"></i>';
      else if (g.rodzaj === 'przed') slupek = '<i class="slupek plan" style="height:' + proc(g.prognoza) + '%"></i>';
      else if (g.rodzaj === 'brak') slupek = '<i class="slupek brak"></i>';
      return '<div class="kol' + (g.h % 3 === 0 ? ' siatka' : '') + '" title="'
        + esc(opis) + '">' + slupek + '</div>';
    }).join('');

    const punkty = godziny.map((g, i) => [(i + 0.5) * 10, 100 - g.prognoza / maks * 100]);
    const granica = godziny.findIndex((g) => g.rodzaj === 'przed');
    const przed = granica < 0 ? '' : '<span class="przed' + (granica > 0 ? ' teraz' : '')
      + '" style="left:' + (granica / n * 100).toFixed(2) + '%"></span>';
    const kolumnySiatki = 'style="grid-template-columns:repeat(' + n + ',1fr)"';
    return '<div class="plotno">' + przed + '<div class="kolumny" ' + kolumnySiatki + '>' + kolumny + '</div>'
      + '<svg viewBox="0 0 ' + n * 10 + ' 100" preserveAspectRatio="none" aria-hidden="true"><path d="'
      + krzywa(punkty, 100) + '" fill="none" stroke="' + PALETA.primaryBright + '" stroke-width="2.4"'
      + ' stroke-linecap="round" vector-effect="non-scaling-stroke"/></svg></div>'
      + '<div class="godziny" ' + kolumnySiatki + '>'
      + godziny.map((g) => '<span>' + (g.h % 3 === 0 ? g.h : '') + '</span>').join('') + '</div>';
  }

  _legenda(godziny) {
    const jest = (rodzaj) => godziny.some((g) => g.rodzaj === rodzaj);
    const poz = (klasa, klucz) => '<span><i class="' + klasa + '"></i>' + esc(this._t(klucz)) + '</span>';
    return '<div class="legenda">'
      + (jest('pomiar') ? poz('prod', 'production') : '')
      + poz('linia', 'forecast')
      + (jest('przed') ? poz('plan', 'ahead') : '')
      + (jest('brak') ? poz('brak', 'gap') : '') + '</div>';
  }

  /** Nazwa dnia z samej daty: liczona w UTC, żeby strefa przeglądarki nie przesunęła jej o dobę. */
  _dzien(data, format = { weekday: 'short' }) {
    return new Date(data + 'T00:00:00Z').toLocaleDateString(LOKALE[jezyk(this._hass)], { ...format, timeZone: 'UTC' });
  }

  _dni(dni) {
    if (!dni.length) return '';
    const maks = Math.max(...dni.map((d) => d.kwh));
    return '<div class="sekcja">' + esc(this._t('next_days')) + ' (kWh)<div class="dni" style="grid-template-columns:repeat('
      + dni.length + ',1fr)">' + dni.map((d) => '<div class="dzien"><b>' + this._n(d.kwh, d.kwh < 10 ? 1 : 0) + '</b>'
      + '<i style="height:' + (maks > 0 ? Math.max(3, d.kwh / maks * 44) : 3).toFixed(0) + 'px"></i><span>'
      + esc(this._dzien(d.data)) + '</span></div>').join('') + '</div></div>';
  }

  _stopka(a, dzis) {
    const klucz = kluczZrodla(a);
    if (!klucz) return '';
    const o = a.last_production_hour;
    const h = o ? liczba(o.hour) : null;
    const dni = o ? dniMiedzy(o.date, dzis) : NaN;
    let kiedy = '';
    if (h !== null && dni >= 0) {
      // Sama nazwa dnia wystarcza do tygodnia wstecz; starszą godzinę opisuje data.
      const dzien = dni === 0 ? '' : this._dzien(o.date, dni < 7 ? undefined : { day: 'numeric', month: 'numeric' }) + ' ';
      kiedy = dzien + this._t('until') + ' ' + dwie(h + 1) + ':00';
    }
    return '<div class="stopka"><span>' + esc(this._t(klucz)) + '</span>'
      + (kiedy ? '<b>' + esc(kiedy) + '</b>' : '') + '</div>';
  }
}

const STYL = '<style>'
  + ':host{display:block}'
  + '.karta{background:linear-gradient(160deg,' + PALETA.surface + ' 0%,' + PALETA.canvas + ' 100%);'
  + 'border:1px solid ' + PALETA.border + ';border-radius:24px;padding:18px;color:' + PALETA.textPrimary + ';'
  + 'font-family:Outfit,"DM Sans",Roboto,system-ui,-apple-system,sans-serif;box-shadow:0 10px 30px rgba(0,0,0,.35);'
  + 'font-variant-numeric:tabular-nums}'
  // Wąska karta: znacznik schodzi pod tytuł, zamiast go ściskać.
  + '.head{display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:8px 12px}'
  + '.nazwa{display:flex;align-items:center;gap:10px;min-width:0}'
  + '.kropka{width:11px;height:11px;border-radius:9999px;flex:0 0 auto}'
  + '.kropka.on{background:' + PALETA.primary + ';box-shadow:0 0 0 4px rgba(52,211,153,.18)}'
  + '.kropka.off{background:' + PALETA.textMuted + ';box-shadow:0 0 0 4px rgba(139,147,161,.18)}'
  + '.tytul{font-size:19px;font-weight:700;letter-spacing:-.2px;min-width:0;overflow:hidden;'
  + 'text-overflow:ellipsis;white-space:nowrap}'
  + '.pigulka{padding:5px 11px;border-radius:9999px;font-size:11px;white-space:nowrap;'
  + 'border:1px solid ' + PALETA.borderMid + '}'
  + '.pigulka.on{color:' + PALETA.primaryBright + ';background:rgba(52,211,153,.10);border-color:rgba(52,211,153,.35)}'
  + '.pigulka.off{color:' + PALETA.textSecondary + ';background:rgba(255,255,255,.03)}'
  // Cztery kafle w rzędzie, a poniżej 320 px treści 2 na 2. Procenty mierzą szerokość karty, nie okna,
  // więc działa to też w wąskiej kolumnie szerokiego dashboardu (media query patrzyłoby na okno).
  + '.kafle{display:grid;grid-template-columns:repeat(auto-fit,minmax(clamp(22%,(320px - 100%)*999,40%),1fr));'
  + 'gap:6px;margin:16px 0 14px}'
  + '.kafel{background:rgba(255,255,255,.03);border:1px solid ' + PALETA.border + ';border-radius:14px;'
  + 'padding:9px 10px;min-width:0}'
  + '.et{display:block;font-size:9.5px;letter-spacing:.5px;text-transform:uppercase;color:' + PALETA.textMuted + ';'
  + 'white-space:nowrap;overflow:hidden;text-overflow:ellipsis}'
  + '.kafel b{display:flex;align-items:baseline;gap:3px;font-size:17px;font-weight:600;margin-top:3px;white-space:nowrap}'
  + '.kafel b i{font-style:normal;font-size:10px;font-weight:500;color:' + PALETA.textMuted + '}'
  + '.plotno{position:relative;height:150px}'
  + '.kolumny{position:relative;display:grid;height:100%}'
  + '.kol{position:relative}'
  + '.kol.siatka{box-shadow:inset 1px 0 0 rgba(255,255,255,.07)}'
  + '.kol:hover{background-color:rgba(255,255,255,.07)}'
  + '.slupek{position:absolute;left:8%;right:8%;bottom:0;border-radius:4px 4px 2px 2px;box-sizing:border-box}'
  + '.prod{background:' + PALETA.amber + '}'
  + '.plan{background:rgba(52,211,153,.20);border:1px solid rgba(52,211,153,.45)}'
  + '.brak{height:9px;border:1px dashed ' + PALETA.textMuted + '}'
  + '.plotno svg{position:absolute;inset:0;width:100%;height:100%;pointer-events:none;overflow:visible}'
  + '.przed{position:absolute;top:0;bottom:0;right:0;'
  + 'background:repeating-linear-gradient(135deg,rgba(255,255,255,.055) 0 1px,transparent 1px 8px)}'
  + '.przed.teraz{border-left:1px dashed rgba(249,250,251,.5)}'
  + '.godziny{display:grid;margin-top:5px}'
  // Podpis co 3 godziny może wystawać poza swoją wąską kolumnę — sąsiednie są puste.
  + '.godziny span{display:flex;justify-content:center;min-width:0;font-size:10px;color:' + PALETA.textMuted + ';white-space:nowrap}'
  + '.legenda{display:flex;flex-wrap:wrap;gap:6px 14px;margin-top:10px;font-size:11.5px;color:' + PALETA.textSecondary + '}'
  + '.legenda span{display:flex;align-items:center;gap:6px;white-space:nowrap}'
  + '.legenda i{width:10px;height:10px;border-radius:3px;box-sizing:border-box}'
  + '.legenda i.linia{width:15px;height:3px;background:' + PALETA.primaryBright + '}'
  + '.sekcja{margin-top:16px;padding-top:14px;border-top:1px solid ' + PALETA.border + ';font-size:12px;'
  + 'color:' + PALETA.textSecondary + '}'
  + '.dni{display:grid;gap:8px;margin-top:10px;align-items:end}'
  + '.dzien{text-align:center;min-width:0}'
  + '.dzien b{display:block;font-size:15px;font-weight:600;color:' + PALETA.textPrimary + ';margin-bottom:5px}'
  + '.dzien i{display:block;border-radius:7px;background:linear-gradient(180deg,' + PALETA.primary + ',rgba(52,211,153,.35))}'
  + '.dzien span{display:block;font-size:11px;margin-top:6px}'
  + '.stopka{margin-top:14px;padding-top:12px;border-top:1px solid ' + PALETA.border + ';display:flex;flex-wrap:wrap;'
  + 'gap:2px 14px;justify-content:space-between;font-size:12px;color:' + PALETA.textSecondary + '}'
  + '.stopka b{color:' + PALETA.textPrimary + ';font-weight:600}'
  + '.pusto{padding:26px 0;text-align:center;color:' + PALETA.textMuted + ';font-size:14px;line-height:1.6}'
  + '</style>';

// Plik ładuje się i jako moduł frontendu, i jako zasób dashboardu — druga kopia nie może rzucić wyjątkiem.
if (!customElements.get('volcast-forecast-card')) {
  customElements.define('volcast-forecast-card', VolcastForecastCard);

  // Lista kart ładuje się, zanim znamy język użytkownika — angielski, jak reszta HA.
  window.customCards = window.customCards || [];
  window.customCards.push({
    type: 'volcast-forecast-card',
    name: 'Volcast Forecast',
    description: I18N.en.card_description,
    preview: true,
  });
}
