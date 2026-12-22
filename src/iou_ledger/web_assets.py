"""Static CSS and JavaScript for the Web UI."""

from __future__ import annotations

import base64
import hashlib

WEB_APP_STYLE = """
<style>
.split-back{margin:0 0 1rem}
.split-admin-bar{margin:0 0 1rem}
.split-admin-form{margin-top:1rem}
.split-form{display:block;margin:0}
.split-fields{display:grid;grid-template-columns:repeat(auto-fit,minmax(12rem,1fr));gap:.1rem 1rem}
.split-fields-top{display:grid;grid-template-columns:minmax(10rem,1.2fr) minmax(8rem,1fr) minmax(6.5rem,.75fr);gap:.1rem 1rem}
.split-fields-top label,.split-fields label,.split-wide{min-height:0;padding:.35rem 0;font-size:.85rem;font-weight:600;color:var(--muted)}
.split-fields-top input,.split-fields-top select,.split-fields input,.split-fields select,.split-wide input,.split-wide select{display:block;width:100%;min-height:44px;
margin-top:.25rem;padding:.5rem .7rem;border:1px solid var(--line-strong);border-radius:var(--radius-sm);
background:var(--surface);color:var(--text);font-weight:400;font-size:1rem}
.split-wide{display:block}
.split-amt{font-weight:650;font-variant-numeric:tabular-nums;white-space:nowrap}
.split-amt.pos{color:var(--ok)}.split-amt.neg{color:var(--bad)}.split-amt.zero{color:var(--muted)}
.split-balances{display:flex;flex-wrap:wrap;gap:1rem 2.2rem;margin:.6rem 0 0}
.split-bal-item{display:grid;gap:.35rem;line-height:1.3}
.split-balances .split-amt{font-size:1.7rem;letter-spacing:-.02em}
.split-balances small{color:var(--muted);font-size:.85rem}
.split-bal-actions{display:flex;flex-wrap:wrap;gap:.4rem;margin-top:.15rem}
.split-bal-actions button{min-height:2rem;padding:.25rem .7rem;font-size:.84rem}
.hero .split-amt,.hero .split-amt.pos,.hero .split-amt.neg,.hero .split-amt.zero{color:#fff}
.hero .split-bal-actions button.secondary{background:rgba(255,255,255,.16);color:#fff;border-color:rgba(255,255,255,.32)}
.hero .split-bal-actions button.secondary:hover{background:rgba(255,255,255,.26)}
.split-group{display:block;color:var(--text);text-decoration:none;transition:border-color .15s,transform .15s}
.split-group:hover{color:var(--text);border-color:var(--faint);transform:translateY(-1px)}
.split-group h2{margin:0}.split-group small{color:var(--muted);font-size:.85rem}
.split-sums{display:flex;flex-wrap:wrap;gap:.3rem 1.2rem;justify-content:flex-end}
.split-sums>span{display:grid;justify-items:end;line-height:1.3}
.split-sums small{font-size:.78rem}
.rows .split-entry-amt{margin-left:auto}
.split-deleted .split-entry-title a,.split-deleted .split-amt{color:var(--muted)}
.split-deleted .split-amt{text-decoration:line-through}
.rows .button,.rows button{min-height:2.4rem;padding:.4rem .8rem;font-size:.9rem}
.rows button.quiet{color:var(--danger)}
.split-footer{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:.6rem 1rem;
margin-top:2rem;padding-top:1rem;border-top:1px solid var(--line)}
.split-footer form{margin:0}
.split-mode-group{margin:.55rem 0 .25rem}
.split-mode-label{display:block;font-size:.85rem;font-weight:600;color:var(--muted);margin-bottom:.35rem}
.split-pills{display:flex;flex-wrap:wrap;gap:.4rem}
.split-pill{position:relative;display:inline-flex;align-items:center;min-height:38px;padding:.35rem .8rem;
border:1px solid var(--line-strong);border-radius:999px;background:var(--surface);color:var(--text);
font-size:.88rem;font-weight:500;cursor:pointer;user-select:none;transition:border-color .15s,background .15s}
.split-pill input{position:absolute;opacity:0;pointer-events:none}
.split-pill:has(input:checked){border-color:var(--accent,var(--ok));background:color-mix(in srgb,var(--accent,var(--ok)) 14%,transparent);
font-weight:650}
.split-pill:has(input:focus-visible){outline:2px solid var(--accent,var(--ok));outline-offset:2px}
.split-panel{display:none;margin:.55rem 0 .35rem;padding:.75rem .9rem;border:1px solid var(--line);border-radius:var(--radius-sm);
background:var(--surface)}
[data-entry-form]:has(input[name="split_mode"][value="percent"]:checked) [data-split-panel="percent"],
[data-entry-form]:has(input[name="split_mode"][value="exact"]:checked) [data-split-panel="exact"]{display:block}
.split-panel-head{display:flex;justify-content:space-between;align-items:center;gap:.5rem;margin-bottom:.45rem;
font-size:.82rem;font-weight:600;text-transform:uppercase;letter-spacing:.04em;color:var(--muted)}
.split-custom-row{display:grid;grid-template-columns:1fr auto minmax(5.5rem,auto);align-items:center;gap:.6rem;
margin:.4rem 0;font-size:.92rem}
.split-input-wrap{display:inline-flex;align-items:center;gap:.3rem}
.split-custom-row input{width:5.8rem;min-height:38px;padding:.35rem .55rem;border:1px solid var(--line-strong);
border-radius:var(--radius-sm);background:var(--bg,var(--surface));color:var(--text);font-size:.95rem;
text-align:right;font-variant-numeric:tabular-nums}
.split-preview{text-align:right;font-size:.86rem;color:var(--muted);font-variant-numeric:tabular-nums;white-space:nowrap}
.split-status{margin-top:.55rem;font-size:.86rem;font-weight:600}
.split-status.pos{color:var(--ok)}.split-status.neg{color:var(--bad)}.split-status.muted{color:var(--muted)}
.split-status.warn{color:var(--warn,#b45309)}
.split-fx-rate-line{display:flex;align-items:center;gap:.45rem;margin-top:.25rem}
.split-fx-rate-line input{margin-top:0;flex:1 1 auto;min-width:6rem}
.split-fx-rate-line span{white-space:nowrap;font-weight:600;color:var(--text)}
.split-fx-asof{display:block;margin-top:.25rem;font-size:.8rem;font-weight:500;color:var(--muted)}
.split-fx-asof.warn{color:var(--warn,#b45309)}
.split-fx-deltas{display:flex;flex-direction:column;align-items:flex-end;gap:.1rem}
.split-flag-note{display:block;margin-top:.25rem;font-size:.85rem;color:var(--warn,#b45309);font-weight:500}
.split-resolved-note{margin-top:.25rem;font-size:.82rem;color:var(--muted)}
.split-resolved-note summary{cursor:pointer;color:var(--muted);font-size:.82rem}
.split-resolved-note p{margin:.2rem 0 0;color:var(--muted)}
.split-inline-action{display:inline-block;position:relative}
.split-inline-action>summary{list-style:none;cursor:pointer;display:inline-flex;align-items:center;
min-height:2.4rem;padding:.4rem .8rem;font-size:.9rem;border:1px solid var(--line-strong);
border-radius:var(--radius-sm);background:var(--surface);color:var(--text)}
.split-inline-action>summary::-webkit-details-marker{display:none}
.split-inline-action[open] form{display:flex;flex-wrap:wrap;gap:.35rem;align-items:center;margin-top:.35rem}
.split-inline-action input[type="text"]{min-height:2.2rem;padding:.25rem .55rem;border:1px solid var(--line-strong);
border-radius:var(--radius-sm);background:var(--surface);color:var(--text);font-size:.88rem;min-width:12rem}
.split-action-details{margin-top:.75rem}
.split-action-details>summary{cursor:pointer;font-weight:600;padding:.35rem 0}
.rows li{align-items:center;gap:.65rem 1rem}
.rows .who{display:block;min-width:0;flex:1 1 20rem}
.split-entry-title{display:flex;align-items:center;flex-wrap:wrap;gap:.35rem .5rem;line-height:1.35}
.split-entry-title b{font-weight:650;overflow-wrap:break-word}
.split-entry-meta{display:block;margin-top:.2rem;color:var(--muted);font-size:.85rem;line-height:1.4}
.split-entry-right{display:flex;align-items:center;flex-wrap:wrap;gap:.5rem;flex-shrink:0;margin-left:auto}
@media(max-width:640px){.split-fields-top{grid-template-columns:1fr}.rows .who{flex-basis:100%}.split-entry-right{margin-left:0;width:100%;justify-content:space-between}
.rows .button,.rows button{width:auto}.rows form{display:inline-block;margin:0}.split-sums{justify-content:flex-start}
.split-sums>span{justify-items:start}.split-custom-row{grid-template-columns:1fr auto}}
@media(prefers-reduced-motion:reduce){.split-group:hover{transform:none}}
.split-toolbar{display:flex;flex-wrap:wrap;gap:.5rem;align-items:end;margin:.2rem 0 .4rem}
.split-toolbar input,.split-toolbar select{min-height:2.6rem;padding:.4rem .65rem;border:1px solid var(--line-strong);
border-radius:var(--radius-sm);background:var(--surface);color:var(--text);font-size:1rem}
.split-toolbar input[type="search"]{flex:1 1 12rem;min-width:0}
.split-head{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:.5rem 1rem}
.split-head h2{margin:0}
.rows li.split-row{position:relative;padding:.85rem .5rem;margin:0 -.5rem}
.rows li.split-row:hover{background:var(--hover,rgba(127,127,127,.08))}
.split-entry-title a{color:inherit;text-decoration:none;font-weight:650;overflow-wrap:anywhere}
.split-entry-title a::after{content:"";position:absolute;inset:0}
.split-entry-title a:focus-visible{outline:none}
.split-entry-title a:focus-visible::after{outline:2px solid var(--accent,var(--ok));border-radius:var(--radius-sm)}
.split-entry-right.split-figures{display:grid;justify-items:end;gap:.1rem;text-align:right}
.split-after{font-size:.8rem;color:var(--muted);font-variant-numeric:tabular-nums;white-space:nowrap}
.split-deleted .split-entry-title a{text-decoration:line-through}
.split-pager{display:flex;align-items:center;justify-content:space-between;gap:1rem;margin-top:1rem;font-size:.9rem;color:var(--muted)}
.hero .button{background:#fff;color:#111827;border-color:#fff}
.hero .button.secondary{background:rgba(255,255,255,.16);color:#fff;border-color:rgba(255,255,255,.32)}
.split-form textarea{display:block;width:100%;min-height:5rem;margin-top:.25rem;padding:.5rem .7rem;border:1px solid var(--line-strong);
border-radius:var(--radius-sm);background:var(--surface);color:var(--text);font:inherit;font-weight:400}
[data-only]{display:none}
[data-entry-form]:has(input[name="kind"][value="expense"]:checked) [data-only="expense"],
[data-entry-form]:has(input[name="kind"]:not([value="expense"]):checked) [data-only="transfer"]{display:block}
.split-history{list-style:none;margin:.4rem 0 0;padding:0}
.split-history>li{padding:.65rem 0;border-top:1px solid var(--line);margin:0}
.split-history>li:first-child{border-top:0}
.split-history small{color:var(--muted);display:block}
.split-history ul{margin:.25rem 0 0;padding-left:1.1rem;font-size:.92rem}
.split-detail-amt{font-size:1.9rem;letter-spacing:-.02em;margin:.1rem 0 .2rem}
.split-detail-amt .split-amt{font-size:inherit}
.split-wrap{overflow-wrap:anywhere;white-space:pre-line}
.split-bal-actions .button,.split-head .button{width:auto}
@media(max-width:640px){.split-toolbar input[type="search"]{flex-basis:60%}.split-toolbar button{width:auto}
.split-toolbar select{flex:1 1 8.5rem;min-width:0;order:1}.split-toolbar a{order:2}
.split-entry-right.split-figures{width:auto;margin-left:auto}.rows li.split-row .who{flex:1 1 9rem}}
</style>
""".strip()

WEB_APP_JS = """\
(function () {
  "use strict";
  var ZERO_DEC = {BIF:1,CLP:1,DJF:1,GNF:1,ISK:1,JPY:1,KMF:1,KRW:1,PYG:1,RWF:1,UGX:1,VND:1,VUV:1,XAF:1,XOF:1,XPF:1};
  var THREE_DEC = {BHD:1,IQD:1,JOD:1,KWD:1,LYD:1,OMR:1,TND:1};

  function decimalsFor(cur) {
    if (ZERO_DEC[cur]) return 0;
    if (THREE_DEC[cur]) return 3;
    return 2;
  }

  function parseNum(val) {
    var cleaned = String(val || "").replace(/,/g, "").replace(/%/g, "").trim();
    if (!cleaned) return 0;
    var n = Number(cleaned);
    return Number.isFinite(n) ? n : NaN;
  }

  function fmtNum(val) {
    var r = Math.round(val * 100) / 100;
    if (Math.abs(r - Math.round(r)) < 1e-9) return String(Math.round(r));
    return r.toFixed(2).replace(/0$/, "");
  }

  function fmtMoneyDisplay(val, cur) {
    var dec = decimalsFor(cur);
    return cur + " " + val.toLocaleString("en-US", {
      minimumFractionDigits: dec,
      maximumFractionDigits: dec
    });
  }

  function fmtPlainAmount(val, cur) {
    var dec = decimalsFor(cur);
    return dec === 0 ? String(Math.round(val)) : val.toFixed(dec);
  }

  function fmtRate(val) {
    if (!Number.isFinite(val) || val <= 0) return "";
    var places = Math.max(6, 5 - Math.floor(Math.log10(val)));
    return val.toFixed(Math.min(places, 20)).replace(/0+$/, "").replace(/\\.$/, "");
  }

  // -- Dates default to the visitor's own calendar day --
  var now = new Date();
  var localDay = [
    now.getFullYear(),
    String(now.getMonth() + 1).padStart(2, "0"),
    String(now.getDate()).padStart(2, "0")
  ].join("-");
  document.querySelectorAll("input[data-default-today]").forEach(function (inp) {
    if (!inp.min || localDay >= inp.min) inp.value = localDay;
  });

  // -- One submit per click; restored when the page comes back from history --
  function setBusy(busy) {
    document.querySelectorAll("form[method='post'] button[type='submit']").forEach(function (btn) {
      btn.disabled = busy;
    });
  }
  document.addEventListener("submit", function (ev) {
    if (!ev.defaultPrevented) window.setTimeout(function () { setBusy(true); }, 0);
  });
  window.addEventListener("pageshow", function () { setBusy(false); });

  // -- Expense split form --
  var form = document.querySelector("[data-entry-form]");
  if (form) {
    var radios = form.querySelectorAll("input[name='split_mode']");
    var amtInput = form.querySelector("input[name='amount']");
    var curSelect = form.querySelector("select[name='currency']");
    var pctPanel = form.querySelector("[data-split-panel='percent']");
    var exactPanel = form.querySelector("[data-split-panel='exact']");
    var pctStatus = form.querySelector("[data-pct-status]");
    var exactStatus = form.querySelector("[data-exact-status]");
    var pctInputs = Array.prototype.slice.call(form.querySelectorAll("input[data-pct-input]"));
    var exactInputs = Array.prototype.slice.call(form.querySelectorAll("input[data-exact-input]"));
    var editedPct = [];
    var editedExact = exactInputs
      .filter(function (inp) { return inp.value.trim() !== ""; })
      .map(function (inp) { return inp.name; });

    function currentMode() {
      for (var i = 0; i < radios.length; i++) {
        if (radios[i].checked) return radios[i].value;
      }
      return "equal";
    }

    function recordEdit(list, key) {
      var idx = list.indexOf(key);
      if (idx !== -1) list.splice(idx, 1);
      list.push(key);
    }

    function rebalance(inputs, edited, targetTotal, changedInput, fixedDecimals) {
      if (inputs.length < 2) return;
      var changedKey = changedInput.name;
      recordEdit(edited, changedKey);
      var v = parseNum(changedInput.value);
      if (!Number.isFinite(v) || v < 0) return;

      if (inputs.length === 2) {
        var other = inputs[0] === changedInput ? inputs[1] : inputs[0];
        var rem = Math.max(0, targetTotal - v);
        other.value = fixedDecimals ? fmtPlainAmount(rem, curSelect.value) : fmtNum(rem);
        return;
      }

      var unedited = inputs.filter(function (inp) {
        return edited.indexOf(inp.name) === -1;
      });
      if (unedited.length === 0) return;
      var used = 0;
      inputs.forEach(function (inp) {
        if (edited.indexOf(inp.name) !== -1) {
          var n = parseNum(inp.value);
          if (Number.isFinite(n) && n >= 0) used += n;
        }
      });
      var remaining = Math.max(0, targetTotal - used);
      var scale = fixedDecimals ? Math.pow(10, decimalsFor(curSelect.value)) : 100;
      var base = Math.floor((remaining * scale) / unedited.length) / scale;
      var allocated = 0;
      unedited.forEach(function (inp, idx) {
        var share = idx === unedited.length - 1 ? Math.max(0, remaining - allocated) : base;
        allocated += share;
        inp.value = fixedDecimals ? fmtPlainAmount(share, curSelect.value) : fmtNum(share);
      });
    }

    function seedExactDefaults() {
      var total = parseNum(amtInput ? amtInput.value : "");
      if (!Number.isFinite(total) || total <= 0 || exactInputs.length === 0) return;
      var anyFilled = exactInputs.some(function (inp) {
        return inp.value.trim() !== "";
      });
      if (anyFilled) return;
      var dec = decimalsFor(curSelect ? curSelect.value : "");
      var scale = Math.pow(10, dec);
      var totalMinor = Math.round(total * scale);
      var base = Math.floor(totalMinor / exactInputs.length);
      var rem = totalMinor - base * exactInputs.length;
      exactInputs.forEach(function (inp, idx) {
        inp.value = ((base + (idx < rem ? 1 : 0)) / scale).toFixed(dec);
      });
    }

    // An untouched even split follows the amount and currency; typed values are left alone.
    function reseedExact() {
      if (currentMode() !== "exact" || editedExact.length > 0) return;
      exactInputs.forEach(function (inp) {
        inp.value = "";
      });
      seedExactDefaults();
    }

    function updatePanels() {
      var mode = currentMode();
      if (mode === "exact") seedExactDefaults();
      updatePreview();
    }

    function tooPrecise(inp, places) {
      var parts = inp.value.replace(/[,%\\s]/g, "").split(".");
      return parts.length > 1 && parts[1].replace(/0+$/, "").length > places;
    }

    function updatePreview() {
      var mode = currentMode();
      var total = parseNum(amtInput ? amtInput.value : "");
      var cur = curSelect ? curSelect.value : "";

      if (pctPanel && mode === "percent") {
        var sum = 0;
        var valid = true;
        var precise = true;
        pctInputs.forEach(function (inp) {
          var pct = parseNum(inp.value);
          if (!Number.isFinite(pct) || pct < 0 || pct > 100) valid = false;
          else sum += pct;
          if (tooPrecise(inp, 2)) precise = false;
          var out = pctPanel.querySelector("[data-pct-preview='" + inp.dataset.pctInput + "']");
          if (out) {
            if (Number.isFinite(total) && total > 0 && Number.isFinite(pct) && pct >= 0) {
              out.textContent = cur + " " + fmtPlainAmount((total * pct) / 100, cur);
            } else {
              out.textContent = "";
            }
          }
        });
        if (pctStatus) {
          var rounded = Math.round(sum * 100) / 100;
          var diff = Math.round((100 - rounded) * 100) / 100;
          if (!valid) {
            pctStatus.className = "split-status neg";
            pctStatus.textContent = "Enter percentages between 0 and 100.";
          } else if (!precise) {
            pctStatus.className = "split-status neg";
            pctStatus.textContent = "Use at most 2 decimal places.";
          } else if (diff === 0) {
            pctStatus.className = "split-status pos";
            pctStatus.textContent = "Total: 100% — Ready";
          } else {
            pctStatus.className = "split-status neg";
            pctStatus.textContent =
              "Total: " + fmtNum(rounded) + "% (" +
              (diff > 0 ? fmtNum(diff) + "% remaining" : fmtNum(Math.abs(diff)) + "% over") + ")";
          }
        }
      }

      if (exactPanel && mode === "exact") {
        var eSum = 0;
        var eValid = true;
        var ePrecise = true;
        var dec = decimalsFor(cur);
        var scale = Math.pow(10, dec);
        exactInputs.forEach(function (inp) {
          var v = parseNum(inp.value);
          if (!Number.isFinite(v) || v < 0) eValid = false;
          else eSum += v;
          if (tooPrecise(inp, dec)) ePrecise = false;
          var out = exactPanel.querySelector("[data-exact-preview='" + inp.dataset.exactInput + "']");
          if (out) {
            if (Number.isFinite(total) && total > 0 && Number.isFinite(v) && v >= 0) {
              out.textContent = fmtNum((v / total) * 100) + "%";
            } else {
              out.textContent = "";
            }
          }
        });
        if (exactStatus) {
          if (!eValid) {
            exactStatus.className = "split-status neg";
            exactStatus.textContent = "Enter valid non-negative amounts.";
          } else if (!ePrecise) {
            exactStatus.className = "split-status neg";
            exactStatus.textContent = cur + " amounts have " +
              (dec ? "at most " + dec + " decimal places." : "no decimal places.");
          } else if (Number.isFinite(total) && total > 0) {
            var eDiff = Math.round((total - eSum) * scale) / scale;
            if (eDiff === 0) {
              exactStatus.className = "split-status pos";
              exactStatus.textContent = "Total: " + cur + " " + eSum.toFixed(dec) + " — Ready";
            } else {
              exactStatus.className = "split-status neg";
              exactStatus.textContent =
                "Allocated: " + cur + " " + eSum.toFixed(dec) + " (" +
                (eDiff > 0 ? cur + " " + eDiff.toFixed(dec) + " remaining" : cur + " " + Math.abs(eDiff).toFixed(dec) + " over") + ")";
            }
          } else {
            exactStatus.className = "split-status muted";
            exactStatus.textContent = "Allocated: " + cur + " " + eSum.toFixed(dec);
          }
        }
      }
    }

    radios.forEach(function (r) {
      r.addEventListener("change", updatePanels);
    });
    if (amtInput) {
      amtInput.addEventListener("input", function () {
        reseedExact();
        if (currentMode() === "exact" && editedExact.length === 1) {
          var total = parseNum(amtInput.value);
          if (Number.isFinite(total) && total > 0) {
            var lastEdited = exactInputs.find(function (inp) {
              return inp.name === editedExact[0];
            });
            if (lastEdited) rebalance(exactInputs, editedExact, total, lastEdited, true);
          }
        }
        updatePreview();
      });
    }
    if (curSelect) {
      curSelect.addEventListener("change", function () {
        reseedExact();
        updatePreview();
      });
    }
    pctInputs.forEach(function (inp) {
      inp.addEventListener("input", function () {
        rebalance(pctInputs, editedPct, 100, inp, false);
        updatePreview();
      });
    });
    exactInputs.forEach(function (inp) {
      inp.addEventListener("input", function () {
        var total = parseNum(amtInput ? amtInput.value : "");
        if (Number.isFinite(total) && total > 0) {
          rebalance(exactInputs, editedExact, total, inp, true);
        }
        updatePreview();
      });
    });
    updatePanels();
  }

  // -- Conversion form: live two-way rate <-> target amount sync --
  var convertForm = document.querySelector("[data-convert-form]");
  if (convertForm) {
    var fxData = null;
    try {
      var rawFx = convertForm.getAttribute("data-fx-rates");
      if (rawFx) fxData = JSON.parse(rawFx);
    } catch (_e) {
      fxData = null;
    }
    var todayIso = convertForm.getAttribute("data-today") || "";
    var fromCurEl = convertForm.querySelector("select[name='from_currency']");
    var toCurEl = convertForm.querySelector("select[name='to_currency']");
    var fromAmtEl = convertForm.querySelector("input[name='from_amount']");
    var rateEl = convertForm.querySelector("input[name='rate']");
    var toAmtEl = convertForm.querySelector("input[name='to_amount']");
    var fromLbl = convertForm.querySelector("[data-fx-from]");
    var toLbl = convertForm.querySelector("[data-fx-to]");
    var asofEl = convertForm.querySelector("[data-fx-asof]");
    var previewEl = convertForm.querySelector("[data-fx-preview]");

    function lookupCrossRate(src, dst) {
      if (!fxData || !fxData.rates || !src || !dst || src === dst) return null;
      var rates = fxData.rates;
      var dates = [];
      var eurSrc = src === "EUR" ? 1 : Number(rates[src] && rates[src].rate);
      var eurDst = dst === "EUR" ? 1 : Number(rates[dst] && rates[dst].rate);
      if (!Number.isFinite(eurSrc) || eurSrc <= 0 || !Number.isFinite(eurDst) || eurDst <= 0) {
        return null;
      }
      if (src !== "EUR" && rates[src] && rates[src].date) dates.push(rates[src].date);
      if (dst !== "EUR" && rates[dst] && rates[dst].date) dates.push(rates[dst].date);
      dates.sort();
      return {rate: eurDst / eurSrc, date: dates[0] || fxData.as_of || ""};
    }

    function isStaleDate(rateDate) {
      if (!rateDate || !todayIso) return false;
      var t1 = Date.parse(rateDate + "T00:00:00Z");
      var t2 = Date.parse(todayIso + "T00:00:00Z");
      if (!Number.isFinite(t1) || !Number.isFinite(t2)) return false;
      return (t2 - t1) / 86400000 > 7;
    }

    function updateFxPreview() {
      var src = fromCurEl ? fromCurEl.value : "";
      var dst = toCurEl ? toCurEl.value : "";
      if (fromLbl) fromLbl.textContent = src;
      if (toLbl) toLbl.textContent = dst;
      if (!previewEl) return;
      var fAmt = parseNum(fromAmtEl ? fromAmtEl.value : "");
      var tAmt = parseNum(toAmtEl ? toAmtEl.value : "");
      if (src && dst && src === dst) {
        previewEl.className = "split-status neg";
        previewEl.textContent = "Source and target currencies must differ.";
      } else if (Number.isFinite(fAmt) && fAmt > 0 && Number.isFinite(tAmt) && tAmt > 0) {
        previewEl.className = "split-status pos";
        previewEl.textContent =
          "Converts " + fmtMoneyDisplay(fAmt, src) + " → " + fmtMoneyDisplay(tAmt, dst);
      } else {
        previewEl.className = "split-status muted";
        previewEl.textContent = "";
      }
    }

    function recalcToFromRate() {
      var fAmt = parseNum(fromAmtEl ? fromAmtEl.value : "");
      var r = parseNum(rateEl ? rateEl.value : "");
      var dst = toCurEl ? toCurEl.value : "";
      if (toAmtEl && Number.isFinite(fAmt) && fAmt > 0 && Number.isFinite(r) && r > 0) {
        toAmtEl.value = fmtPlainAmount(fAmt * r, dst);
      }
      updateFxPreview();
    }

    function recalcRateFromTo() {
      var fAmt = parseNum(fromAmtEl ? fromAmtEl.value : "");
      var tAmt = parseNum(toAmtEl ? toAmtEl.value : "");
      if (rateEl && Number.isFinite(fAmt) && fAmt > 0 && Number.isFinite(tAmt) && tAmt > 0) {
        rateEl.value = fmtRate(tAmt / fAmt);
      }
      updateFxPreview();
    }

    function applyAutoRate() {
      var src = fromCurEl ? fromCurEl.value : "";
      var dst = toCurEl ? toCurEl.value : "";
      var found = lookupCrossRate(src, dst);
      if (found) {
        if (rateEl) rateEl.value = fmtRate(found.rate);
        if (asofEl) {
          var stale = isStaleDate(found.date);
          asofEl.className = stale ? "split-fx-asof warn" : "split-fx-asof";
          asofEl.textContent = found.date
            ? "Auto-filled as of " + found.date + (stale ? " (stale > 7 days)" : "")
            : "";
        }
        recalcToFromRate();
      } else {
        if (rateEl) rateEl.value = "";
        if (toAmtEl) toAmtEl.value = "";
        if (asofEl) {
          asofEl.className = "split-fx-asof";
          asofEl.textContent = "Enter rate manually.";
        }
        updateFxPreview();
      }
    }

    if (fromAmtEl) fromAmtEl.addEventListener("input", recalcToFromRate);
    function markCustomRate() {
      if (!asofEl) return;
      asofEl.className = "split-fx-asof";
      asofEl.textContent = "Your own rate.";
    }

    if (rateEl) rateEl.addEventListener("input", function () { markCustomRate(); recalcToFromRate(); });
    if (toAmtEl) toAmtEl.addEventListener("input", function () { markCustomRate(); recalcRateFromTo(); });
    if (fromCurEl) fromCurEl.addEventListener("change", applyAutoRate);
    if (toCurEl) toCurEl.addEventListener("change", applyAutoRate);

    updateFxPreview();
  }
})();
"""

WEB_APP_JS_CSP_HASH = (
    "'sha256-"
    + base64.b64encode(hashlib.sha256(WEB_APP_JS.encode("utf-8")).digest()).decode("ascii")
    + "'"
)
