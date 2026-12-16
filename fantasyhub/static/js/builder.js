/* Team builder. All rules are re-checked on the server; this file gives instant feedback. */
(function () {
  'use strict';
  var root = document.getElementById('builder');
  if (!root) return;
  var teamId = root.dataset.teamId, csrf = root.dataset.csrf, pricingUrl = root.dataset.pricing;

  var S = null;            // server state
  var pool = {};           // id -> athlete
  var selected = [];       // ids in the squad (draft)
  var locked = {};         // id -> true (used by "build around")
  var captain = null, vice = null;
  var flt = { type: 'ALL', club: '', q: '', sort: 'auto', affordable: false, hideOut: true };
  var sug = null;          // last suggestion
  var msg = { errors: [], ok: '' };
  var objective = 'points', chipChoice = '', saveChip = '';

  // ------------------------------------------------------------------ helpers
  function el(tag, attrs, kids) {
    var n = document.createElement(tag);
    Object.keys(attrs || {}).forEach(function (k) {
      if (k === 'class') n.className = attrs[k];
      else if (k === 'text') n.textContent = attrs[k];
      else if (k.slice(0, 2) === 'on') n.addEventListener(k.slice(2), attrs[k]);
      else if (attrs[k] !== false && attrs[k] !== null && attrs[k] !== undefined) n.setAttribute(k, attrs[k]);
    });
    (kids || []).forEach(function (c) { if (c) n.appendChild(typeof c === 'string' ? document.createTextNode(c) : c); });
    return n;
  }
  function api(path, body) {
    var opt = { method: body ? 'POST' : 'GET', headers: { 'X-CSRF-Token': csrf } };
    if (body) { opt.headers['Content-Type'] = 'application/json'; opt.body = JSON.stringify(body); }
    return fetch('/api/teams/' + teamId + path, opt).then(function (r) {
      return r.json().then(function (j) { return { status: r.status, body: j }; });
    });
  }
  function fmt(v) {
    var f = S.game.cfg.format || {};
    return (f.prefix || '') + Number(v).toFixed(f.decimals == null ? 1 : f.decimals) + (f.suffix || '');
  }
  function cfg() { return S.game.cfg; }
  function typeLabel(code) { var t = cfg().types.filter(function (x) { return x.code === code; })[0]; return t ? t.short || t.code : code; }
  function squad() { return selected.map(function (i) { return pool[i]; }).filter(Boolean); }
  function cost() { return squad().reduce(function (a, p) { return a + p.price; }, 0); }
  function size() { return cfg().squad_slots.reduce(function (a, s) { return a + s.count; }, 0); }
  function budget() {
    var t = S.team;
    if (!t.initialized && t.mid_season && t.bank_input !== null) return cost() + t.bank_input;
    return t.budget_total;
  }
  function hasPred() { return S.pool.some(function (p) { return p.ep !== undefined; }); }
  function score(p) { return p.ep !== undefined ? p.ep : (p.form || 0); }

  // slot matching (same idea as the server: bipartite matching of players to slots)
  function slotsExpanded() {
    var out = [];
    cfg().squad_slots.forEach(function (s) { for (var i = 0; i < s.count; i++) out.push({ slot: s.slot, idx: i, label: s.label, accepts: s.accepts }); });
    return out;
  }
  function assign(players) {
    var slots = slotsExpanded(), matchSlot = slots.map(function () { return -1; }), unmatched = [];
    function tryP(pi, seen) {
      for (var si = 0; si < slots.length; si++) {
        if (slots[si].accepts.indexOf(players[pi].type) >= 0 && !seen[si]) {
          seen[si] = true;
          if (matchSlot[si] < 0 || tryP(matchSlot[si], seen)) { matchSlot[si] = pi; return true; }
        }
      }
      return false;
    }
    players.forEach(function (p, i) { if (!tryP(i, {})) unmatched.push(p); });
    return { slots: slots.map(function (s, i) { return { slot: s, player: matchSlot[i] >= 0 ? players[matchSlot[i]] : null }; }), unmatched: unmatched };
  }
  function chooseLineup(players) {
    var lu = cfg().lineup;
    if (!lu) return { starters: players.map(function (p) { return p.id; }), bench: [] };
    var byType = {}, chosen = [], counts = {};
    players.forEach(function (p) { (byType[p.type] = byType[p.type] || []).push(p); });
    Object.keys(byType).forEach(function (t) { byType[t].sort(function (a, b) { return score(b) - score(a); }); });
    Object.keys(lu.min).forEach(function (t) {
      var take = (byType[t] || []).slice(0, lu.min[t]); chosen = chosen.concat(take); counts[t] = take.length;
    });
    var rest = [];
    Object.keys(byType).forEach(function (t) { rest = rest.concat(byType[t].slice(counts[t] || 0)); });
    rest.sort(function (a, b) { return score(b) - score(a); });
    rest.forEach(function (p) {
      if (chosen.length >= lu.size) return;
      if ((counts[p.type] || 0) < (lu.max[p.type] == null ? 99 : lu.max[p.type])) { chosen.push(p); counts[p.type] = (counts[p.type] || 0) + 1; }
    });
    var ids = {}; chosen.forEach(function (p) { ids[p.id] = true; });
    return { starters: chosen.map(function (p) { return p.id; }), bench: players.filter(function (p) { return !ids[p.id]; }).map(function (p) { return p.id; }) };
  }
  function clubCount(club) { return squad().filter(function (p) { return p.club === club; }).length; }

  function canAdd(p) {
    if (selected.indexOf(p.id) >= 0) return 'Already in your squad';
    if (p.inactive) return 'No longer available';
    if (selected.length >= size()) return 'Squad is full';
    var trial = squad().concat([p]);
    if (assign(trial).unmatched.length) return 'No free ' + typeLabel(p.type) + ' slot';
    var cap = cfg().club_cap;
    if (cap && clubCount(p.club) >= cap) return 'Max ' + cap + ' from ' + p.club;
    if (cost() + p.price > budget() + 1e-9) return 'Not enough budget';
    return '';
  }
  function transfersMade() {
    if (!S.team.initialized) return 0;
    var cur = {}; selected.forEach(function (i) { cur[i] = 1; });
    return S.team.squad_ids.filter(function (i) { return !cur[i]; }).length;
  }

  // ------------------------------------------------------------------ actions
  function add(id) {
    var p = pool[id]; var why = canAdd(p);
    if (why) { msg = { errors: [why], ok: '' }; render(); return; }
    selected.push(id); msg = { errors: [], ok: '' }; sug = null; render();
  }
  function remove(id) {
    selected = selected.filter(function (i) { return i !== id; });
    delete locked[id]; if (captain === id) captain = null; if (vice === id) vice = null;
    msg = { errors: [], ok: '' }; sug = null; render();
  }
  function setCaptain(id) { if (captain === id) captain = null; else { captain = id; if (vice === id) vice = null; } render(); }
  function setVice(id) { if (vice === id) vice = null; else { vice = id; if (captain === id) captain = null; } render(); }
  function toggleLock(id) { if (locked[id]) delete locked[id]; else locked[id] = true; render(); }
  function reset() {
    selected = S.team.squad_ids.slice(); captain = S.team.captain_id; vice = S.team.vice_id; locked = {};
    msg = { errors: [], ok: '' }; sug = null; render();
  }

  function save() {
    api('/save', { player_ids: selected, captain_id: captain, vice_id: vice, chip: saveChip || null }).then(function (r) {
      if (r.body.ok) {
        S.team = r.body.team; msg = { errors: [], ok: r.body.message }; saveChip = '';
        selected = S.team.squad_ids.slice(); captain = S.team.captain_id; vice = S.team.vice_id; sug = null;
      } else { msg = { errors: r.body.errors || [r.body.error || 'Could not save.'], ok: '' }; }
      render();
    }).catch(function () { msg = { errors: ['Network problem. Try again.'], ok: '' }; render(); });
  }

  function suggest(mode) {
    var body = { mode: mode, objective: objective, locked: Object.keys(locked).map(Number), chip: chipChoice || null };
    if (mode === 'transfers') body.current_ids = selected;
    msg = { errors: [], ok: 'Working out the best option…' }; render();
    api('/suggest', body).then(function (r) {
      if (r.status !== 200) {
        msg = { errors: [r.body.error || 'No suggestion available.'], ok: '', upgrade: r.body.upgrade }; sug = null;
      } else { sug = r.body; sug.mode = mode; msg = { errors: [], ok: '' }; }
      render();
    }).catch(function () { msg = { errors: ['Network problem. Try again.'], ok: '' }; render(); });
  }
  function applySuggestion() {
    selected = sug.squad_ids.slice(); captain = sug.captain_id; vice = sug.vice_id; locked = {};
    msg = { errors: [], ok: 'Suggestion applied to your draft. Review it, then press Save.' }; sug = null; render();
  }
  function applySwap(s) {
    selected = selected.filter(function (i) { return i !== s.out.id; }); selected.push(s.in.id);
    if (captain === s.out.id) captain = null; if (vice === s.out.id) vice = null;
    var why = '';
    msg = { errors: [], ok: 'Swap applied to your draft. Press Save to confirm.' }; sug = null; render();
  }

  // ------------------------------------------------------------------ rendering
  function slotCard(entry, bench) {
    var p = entry.player;
    if (!p) {
      var label = entry.slot.accepts.map(typeLabel).join('/');
      return el('div', { class: 'slot empty', title: 'Pick a ' + label, onclick: function () { flt.type = entry.slot.accepts.length === 1 ? entry.slot.accepts[0] : 'ALL'; render(); } },
        [el('div', { text: '+' }), el('div', { class: 'small', text: label })]);
    }
    var cls = 'slot' + (bench ? ' bench' : '') + (captain === p.id ? ' cap' : '') + (p.inactive ? ' removed' : '');
    var tools = [];
    var cap = cfg().captain;
    if (cap && cap.types.indexOf(p.type) >= 0 && !bench) {
      tools.push(el('button', { class: 'tool' + (captain === p.id ? ' on' : ''), type: 'button', title: cap.label, onclick: function () { setCaptain(p.id); }, text: 'C' }));
      if (cap.vice) tools.push(el('button', { class: 'tool' + (vice === p.id ? ' on' : ''), type: 'button', title: 'Vice-captain', onclick: function () { setVice(p.id); }, text: 'V' }));
    }
    tools.push(el('button', { class: 'tool lock' + (locked[p.id] ? ' on' : ''), type: 'button', title: 'Keep this athlete when building a suggestion', onclick: function () { toggleLock(p.id); }, text: locked[p.id] ? 'Kept' : 'Keep' }));
    tools.push(el('button', { class: 'tool', type: 'button', title: 'Remove', onclick: function () { remove(p.id); }, text: '✕' }));
    return el('div', { class: cls }, [
      el('div', { class: 'nm', text: p.name, title: p.name }),
      el('div', { class: 'cl', text: p.inactive ? 'REMOVED – replace' : p.club }),
      el('div', { class: 'pr', text: fmt(p.price) + (p.ep !== undefined ? ' · ' + p.ep.toFixed(1) + ' xP' : '') }),
      el('div', { class: 'tools' }, tools)
    ]);
  }

  function renderBoard() {
    var sq = squad(), a = assign(sq), lu = chooseLineup(sq), startSet = {};
    lu.starters.forEach(function (i) { startSet[i] = true; });
    var plain = !cfg().lineup && S.game.sport !== 'football';
    var board = el('div', { class: 'pitch' + (plain ? ' plain' : '') });
    var groups = {};
    a.slots.forEach(function (x) { (groups[x.slot.slot] = groups[x.slot.slot] || []).push(x); });
    var order = cfg().squad_slots.map(function (s) { return s.slot; });
    var cl = cfg().lineup;
    // football style: show starters by position, then a bench row
    var benchEntries = [];
    order.forEach(function (name) {
      var entries = groups[name] || [];
      var shown = entries.filter(function (e) { return !(cl && e.player && !startSet[e.player.id]); });
      entries.forEach(function (e) { if (cl && e.player && !startSet[e.player.id]) benchEntries.push(e); });
      var label = cfg().squad_slots.filter(function (s) { return s.slot === name; })[0].label;
      board.appendChild(el('div', { class: 'row' }, [el('h4', { text: label }),
        el('div', { class: 'slots' }, shown.map(function (e) { return slotCard(e, false); }))]));
    });
    if (benchEntries.length) {
      board.appendChild(el('div', { class: 'row' }, [el('h4', { text: 'Bench' }),
        el('div', { class: 'slots' }, benchEntries.map(function (e) { return slotCard(e, true); }))]));
    }
    return board;
  }

  function renderHeader() {
    var c = cost(), b = budget(), left = b - c, pct = Math.min(100, Math.max(0, c / b * 100));
    var tr = cfg().transfers || {}, made = transfersMade();
    var stats = [
      stat('Squad value', fmt(c)), stat('Bank', fmt(left), left < -1e-9), stat('Budget', fmt(b)),
      stat('Athletes', selected.length + ' / ' + size())
    ];
    if (!tr.unlimited) {
      stats.push(stat('Free transfers', String(S.team.free_transfers)));
      if (S.team.initialized) {
        var hit = Math.max(0, made - S.team.free_transfers) * (tr.hit_cost || 0);
        stats.push(stat('Transfers now', made + (hit ? ' (−' + hit + ' pts)' : '')));
      }
    }
    var meter = el('div', { class: 'meter' + (left < -1e-9 ? ' over' : '') }, [el('i', { style: 'width:' + pct + '%' })]);
    return el('div', {}, [el('div', { class: 'statbar' }, stats), meter]);
  }
  function stat(label, value, bad) {
    return el('div', { class: 'stat' }, [el('b', { text: value, style: bad ? 'color:#c62828' : null }), el('span', { text: label })]);
  }

  function renderChips() {
    var chips = cfg().chips || []; if (!chips.length) return null;
    var have = S.team.chips || {};
    return el('div', { class: 'mt' }, [el('div', { class: 'small muted', text: 'Chips left' }),
      el('div', { class: 'chips' }, chips.map(function (c) {
        var n = have[c.code] || 0;
        return el('span', { class: 'chip' + (n ? '' : ' used'), title: c.desc, text: c.name + ' × ' + n });
      }))]);
  }

  function renderActions() {
    var box = el('div', { class: 'gap mt' });
    var saveBtn = el('button', { class: 'btn primary', type: 'button', onclick: save, text: S.team.initialized ? 'Confirm changes' : 'Save squad' });
    box.appendChild(saveBtn);
    box.appendChild(el('button', { class: 'btn', type: 'button', onclick: reset, text: 'Reset to saved' }));
    var wc = (cfg().chips || []).filter(function (c) { return c.effect === 'unlimited_transfers' && (S.team.chips[c.code] || 0) > 0; });
    if (S.team.initialized && wc.length) {
      var sel = el('select', { class: 'inline', style: 'width:auto', onchange: function (e) { saveChip = e.target.value; } },
        [el('option', { value: '', text: 'No chip' })].concat(wc.map(function (c) { return el('option', { value: c.code, text: 'Play ' + c.name, selected: saveChip === c.code ? 'selected' : false }); })));
      box.appendChild(sel);
    }
    return box;
  }

  function renderMessages() {
    var box = el('div');
    if (msg.errors.length) {
      var ul = el('ul', {}, msg.errors.map(function (e) { return el('li', { text: e }); }));
      var kids = [ul];
      if (msg.upgrade) kids.push(el('a', { href: pricingUrl, text: 'See plans →' }));
      box.appendChild(el('div', { class: 'errors' }, kids));
    }
    if (msg.ok) box.appendChild(el('div', { class: 'okmsg', text: msg.ok }));
    return box;
  }

  function renderSuggest() {
    var acc = S.access, panel = el('div', { class: 'panel' });
    panel.appendChild(el('h3', { text: 'Suggestions' }));
    if (!acc.suggestions) {
      panel.appendChild(el('p', { class: 'small muted', text: 'Team suggestions and the transfer planner use the prediction engine and are part of the paid plans.' }));
      panel.appendChild(el('a', { class: 'btn small', href: pricingUrl, text: 'See plans' }));
      return panel;
    }
    var objSel = el('select', { class: 'inline', style: 'width:auto', onchange: function (e) { objective = e.target.value; } },
      [['points', 'Maximise points'], ['balanced', 'Balanced (points + value growth)'], ['value', 'Maximise value growth']].map(function (o) {
        return el('option', { value: o[0], text: o[1], selected: objective === o[0] ? 'selected' : false });
      }));
    var buttons = [
      el('button', { class: 'btn small', type: 'button', onclick: function () { suggest('scratch'); }, text: 'Build me a team' }),
      el('button', { class: 'btn small', type: 'button', onclick: function () { suggest('around'); }, text: 'Build around kept athletes' })
    ];
    var plan = el('button', { class: 'btn small', type: 'button', onclick: function () { suggest('transfers'); }, text: 'Plan my transfers', disabled: acc.planner ? false : 'disabled', title: acc.planner ? '' : 'Part of a higher plan' });
    buttons.push(plan);
    panel.appendChild(el('div', { class: 'gap' }, [el('span', { class: 'small', text: 'Goal:' }), objSel]));
    var chipOpts = (cfg().chips || []).filter(function (c) { return c.effect.indexOf('unlimited_transfers') === 0 && (S.team.chips[c.code] || 0) > 0; });
    if (chipOpts.length) {
      var cs = el('select', { class: 'inline', style: 'width:auto', onchange: function (e) { chipChoice = e.target.value; } },
        [el('option', { value: '', text: 'No chip' })].concat(chipOpts.map(function (c) { return el('option', { value: c.code, text: 'Plan with ' + c.name, selected: chipChoice === c.code ? 'selected' : false }); })));
      panel.appendChild(el('div', { class: 'gap mt' }, [el('span', { class: 'small', text: 'Chip:' }), cs]));
    }
    panel.appendChild(el('div', { class: 'gap mt' }, buttons));
    panel.appendChild(el('div', { class: 'hint', text: 'Mark athletes you want to keep with “Keep”, then use “Build around kept athletes”. “Plan my transfers” starts from your current squad and respects your free transfers.' }));
    if (sug) panel.appendChild(renderSuggestion());
    return panel;
  }

  function names(list) { return list.map(function (t) { return t.name; }).join(', '); }
  function renderSuggestion() {
    var box = el('div', { class: 'sug mt' });
    var head = 'Game day ' + sug.gameday + ' · expected ' + sug.expected_points.toFixed(1) + ' pts · cost ' + fmt(sug.cost);
    box.appendChild(el('div', {}, [el('b', { text: head }),
      el('div', { class: 'small muted', text: 'Predicted value change if it plays out: ' + (sug.value_change >= 0 ? '+' : '') + Number(sug.value_change).toFixed(1) + ' (an estimate)' })]));
    if (sug.mode === 'transfers') {
      box.appendChild(el('div', { class: 'small mt', text: sug.n_transfers + ' transfer(s) · ' + sug.free_transfers + ' free · hit −' + sug.points_hit + ' · net ' + sug.net_points.toFixed(1) + ' pts' }));
      var ul = el('ul');
      sug.transfers_out.forEach(function (o, i) {
        var inn = sug.transfers_in[i];
        ul.appendChild(el('li', { text: 'OUT ' + o.name + ' (' + o.ep.toFixed(1) + ' xP, ' + fmt(o.price) + ')  →  IN ' + (inn ? inn.name + ' (' + inn.ep.toFixed(1) + ' xP, ' + fmt(inn.price) + (inn.dv ? ', value ' + (inn.dv > 0 ? '+' : '') + inn.dv.toFixed(1) : '') + ')' : '—') }));
      });
      if (!sug.transfers_out.length) ul.appendChild(el('li', { text: 'No transfers needed: your squad is already the best option.' }));
      box.appendChild(ul);
      if (sug.chip_advice && sug.chip_advice.length) {
        box.appendChild(el('div', { class: 'small mt', text: 'Chips you hold, estimated gain this game day: ' + sug.chip_advice.map(function (c) { return c.name + (c.gain === null ? '' : ' ' + (c.gain >= 0 ? '+' : '') + c.gain.toFixed(1)); }).join(' · ') }));
      }
      if (sug.single_transfers && sug.single_transfers.length) {
        box.appendChild(el('div', { class: 'mt' }, [el('b', { class: 'small', text: 'Best single swaps' })]));
        var ul2 = el('ul');
        sug.single_transfers.slice(0, 6).forEach(function (s) {
          ul2.appendChild(el('li', {}, [
            el('span', { text: s.out.name + ' → ' + s.in.name + '  (' + (s.gain >= 0 ? '+' : '') + s.gain.toFixed(2) + ': ' + s.ep_gain.toFixed(1) + ' xP' + (s.dv_gain ? ', value ' + (s.dv_gain > 0 ? '+' : '') + s.dv_gain.toFixed(1) : '') + ')  ' }),
            el('button', { class: 'btn small', type: 'button', onclick: function () { applySwap(s); }, text: 'Apply' })]));
        });
        box.appendChild(ul2);
      }
    } else {
      var sqIds = {}; sug.squad_ids.forEach(function (i) { sqIds[i] = 1; });
      var lst = S.pool.filter(function (p) { return sqIds[p.id]; }).sort(function (a, b) { return a.type < b.type ? -1 : 1; });
      box.appendChild(el('div', { class: 'small', text: lst.map(function (p) { return typeLabel(p.type) + ' ' + p.name; }).join(' · ') }));
    }
    box.appendChild(el('div', { class: 'gap mt' }, [el('button', { class: 'btn primary small', type: 'button', onclick: applySuggestion, text: 'Use this squad' }),
      el('button', { class: 'btn small', type: 'button', onclick: function () { sug = null; render(); }, text: 'Dismiss' })]));
    return box;
  }

  // pool -------------------------------------------------------------
  function filteredPool() {
    var q = flt.q.toLowerCase(), left = budget() - cost();
    var list = S.pool.filter(function (p) {
      if (p.inactive) return false;
      if (flt.type !== 'ALL' && p.type !== flt.type) return false;
      if (flt.club && p.club !== flt.club) return false;
      if (q && p.name.toLowerCase().indexOf(q) < 0 && p.club.toLowerCase().indexOf(q) < 0) return false;
      if (flt.affordable && selected.indexOf(p.id) < 0 && p.price > left + 1e-9) return false;
      if (flt.hideOut && (p.status === 'out' || p.status === 'suspended')) return false;
      return true;
    });
    var key = flt.sort === 'auto' ? (hasPred() ? 'ep' : 'form') : flt.sort;
    list.sort(function (a, b) {
      if (key === 'price') return b.price - a.price;
      if (key === 'name') return a.name < b.name ? -1 : 1;
      var av = a[key] == null ? -1e9 : a[key], bv = b[key] == null ? -1e9 : b[key];
      return bv - av;
    });
    return list;
  }

  function renderPool() {
    var wrap = el('div', { class: 'card pool' });
    wrap.appendChild(el('h2', { text: 'Athlete pool' }));
    var pills = [el('button', { class: 'pill' + (flt.type === 'ALL' ? ' on' : ''), type: 'button', onclick: function () { flt.type = 'ALL'; render(); }, text: 'All' })];
    cfg().types.forEach(function (t) {
      pills.push(el('button', { class: 'pill' + (flt.type === t.code ? ' on' : ''), type: 'button', onclick: function () { flt.type = t.code; render(); }, text: t.label }));
    });
    wrap.appendChild(el('div', { class: 'pills mb' }, pills));
    var clubs = {}; S.pool.forEach(function (p) { clubs[p.club] = 1; });
    var clubSel = el('select', { class: 'inline', style: 'width:auto', onchange: function (e) { flt.club = e.target.value; render(); } },
      [el('option', { value: '', text: 'All clubs / teams' })].concat(Object.keys(clubs).sort().map(function (c) { return el('option', { value: c, text: c, selected: flt.club === c ? 'selected' : false }); })));
    var search = el('input', { type: 'search', placeholder: 'Search name or club', value: flt.q, class: 'inline', style: 'width:180px' });
    search.addEventListener('input', function (e) { flt.q = e.target.value; renderPoolRows(); });
    var sorts = [['auto', hasPred() ? 'Expected points' : 'Form'], ['price', 'Price'], ['form', 'Form'], ['total', 'Total points'], ['name', 'Name']];
    if (hasPred()) sorts.splice(1, 0, ['dv', 'Value change']);
    var sortSel = el('select', { class: 'inline', style: 'width:auto', onchange: function (e) { flt.sort = e.target.value; renderPoolRows(); } },
      sorts.map(function (s) { return el('option', { value: s[0], text: 'Sort: ' + s[1], selected: flt.sort === s[0] ? 'selected' : false }); }));
    var aff = el('label', { class: 'check', style: 'margin:0' }, [el('input', { type: 'checkbox', checked: flt.affordable ? 'checked' : false, onchange: function (e) { flt.affordable = e.target.checked; renderPoolRows(); } }), 'Affordable only']);
    wrap.appendChild(el('div', { class: 'filters' }, [clubSel, search, sortSel, aff]));
    var tbl = el('div', { class: 'poollist', id: 'poolrows' });
    wrap.appendChild(tbl);
    return wrap;
  }
  function renderPoolRows() {
    var host = document.getElementById('poolrows'); if (!host) return;
    var pred = hasPred();
    var head = ['', 'Athlete', 'Price', 'Form'].concat(pred ? ['xPts', 'Value Δ'] : []).concat(['Fixture', '']);
    var table = el('table', {}, [el('thead', {}, [el('tr', {}, head.map(function (h, i) { return el('th', { class: (i === 2 || i === 3 || (pred && (i === 4 || i === 5))) ? 'num' : '', text: h }); }))])]);
    var body = el('tbody');
    filteredPool().slice(0, 120).forEach(function (p) {
      var inSq = selected.indexOf(p.id) >= 0, why = inSq ? '' : canAdd(p);
      var tr = el('tr', { class: (inSq ? 'in' : '') + (!inSq && why ? ' off' : '') });
      tr.appendChild(el('td', {}, [el('span', { class: 'badge', text: typeLabel(p.type) })]));
      var nameCell = el('td', {}, [el('b', { text: p.name }), el('div', { class: 'muted small', text: p.club + (p.status !== 'available' ? ' · ' + p.status : '') })]);
      tr.appendChild(nameCell);
      tr.appendChild(el('td', { class: 'num', text: fmt(p.price) }));
      tr.appendChild(el('td', { class: 'num', text: p.form == null ? '–' : p.form.toFixed(1) }));
      if (pred) {
        tr.appendChild(el('td', { class: 'num', text: p.ep === undefined ? '–' : p.ep.toFixed(1), title: p.p10 !== undefined ? 'Likely range ' + p.p10 + ' to ' + p.p90 : '' }));
        var dv = p.dv || 0;
        tr.appendChild(el('td', { class: 'num ' + (dv > 0 ? 'up' : dv < 0 ? 'down' : ''), text: dv ? (dv > 0 ? '+' : '') + dv.toFixed(1) : '–' }));
      }
      tr.appendChild(el('td', { class: 'small', text: p.fixture || '' }));
      var btn = inSq ? el('button', { class: 'btn small', type: 'button', onclick: function () { remove(p.id); }, text: 'Remove' })
        : el('button', { class: 'btn small primary', type: 'button', disabled: why ? 'disabled' : false, title: why, onclick: function () { add(p.id); }, text: 'Add' });
      tr.appendChild(el('td', { class: 'right' }, [btn]));
      body.appendChild(tr);
    });
    table.appendChild(body);
    host.innerHTML = ''; host.appendChild(table);
  }

  function render() {
    pool = {}; S.pool.forEach(function (p) { pool[p.id] = p; });
    root.innerHTML = '';
    var left = el('div', {}, [
      el('div', { class: 'card' }, [
        el('div', { class: 'spread' }, [el('h2', { text: 'Your squad' }),
          el('span', { class: 'small muted', text: S.game.next_gameday ? S.game.cfg.gameday_label + ' ' + S.game.next_gameday + ' is next · plan: ' + S.access.tier : '' })]),
        renderHeader(), renderBoard(), renderChips(), renderMessages(), renderActions(),
        el('div', { class: 'hint', text: cfg().lineup ? 'The starting lineup is picked automatically from your squad using the predictions (or form). Bench athletes are shown separately.' : '' })
      ]),
      renderSuggest()
    ]);
    root.appendChild(el('div', { class: 'builder' }, [left, renderPool()]));
    renderPoolRows();
  }

  // ------------------------------------------------------------------ boot
  api('/state').then(function (r) {
    if (r.status !== 200) { root.innerHTML = ''; root.appendChild(el('div', { class: 'errors', text: r.body.error || 'Could not load this team.' })); return; }
    S = r.body; selected = S.team.squad_ids.slice(); captain = S.team.captain_id; vice = S.team.vice_id;
    render();
  });

  var rn = document.getElementById('renamebtn');
  if (rn) rn.addEventListener('click', function () {
    var name = window.prompt('New team name', document.getElementById('teamname').textContent);
    if (!name) return;
    api('/rename', { name: name }).then(function (r) {
      if (r.body.ok) document.getElementById('teamname').textContent = r.body.name; else window.alert(r.body.error || 'Could not rename.');
    });
  });
})();
