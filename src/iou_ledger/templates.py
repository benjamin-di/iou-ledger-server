"""Server-rendered HTML for the iou-ledger Web UI, in the shared Connect suite design."""

from __future__ import annotations

import base64
import hashlib
import html
import json
import re
from contextvars import ContextVar
from decimal import Decimal
from typing import Any

from signin_window.connections import Suite, badge
from signin_window.connections import page as suite_page

from .fx import compute_cross_rate, convert_minor_amount, format_fx_rate, is_rate_stale
from .models import (
    DelegateRecord,
    EntryRecord,
    GroupRecord,
    format_minor_plain,
    format_money,
)

# The signed-in visitor's sibling applications for the page being rendered. The web layer sets it
# once per request, before any template runs, so every page carries the same top bar.
CURRENT_SUITE: ContextVar[Suite | None] = ContextVar("iou_ledger_suite", default=None)

_LOGIN_URL = "/connections/login"
_FX_NOTE_RE = re.compile(r"^FX rate:\s*1\s+([A-Z]{3})\s*=\s*([0-9.]+)\s+([A-Z]{3})$")

_EXTRA_STYLE = """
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
.rows li.split-deleted .who,.rows li.split-deleted .split-entry-amt{opacity:.55}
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
[data-expense-form]:has(input[name="split_mode"][value="percent"]:checked) [data-split-panel="percent"],
[data-expense-form]:has(input[name="split_mode"][value="exact"]:checked) [data-split-panel="exact"]{display:block}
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
    return val.toFixed(6).replace(/0+$/, "").replace(/\\.$/, "");
  }

  // -- Expense split form --
  var form = document.querySelector("[data-expense-form]");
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
    var editedExact = [];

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
        other.value = fixedDecimals ? rem.toFixed(2) : fmtNum(rem);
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
      var base = Math.floor((remaining * 100) / unedited.length) / 100;
      var allocated = 0;
      unedited.forEach(function (inp, idx) {
        var share = idx === unedited.length - 1 ? Math.max(0, remaining - allocated) : base;
        allocated += share;
        inp.value = fixedDecimals ? share.toFixed(2) : fmtNum(share);
      });
    }

    function seedExactDefaults() {
      var total = parseNum(amtInput ? amtInput.value : "");
      if (!Number.isFinite(total) || total <= 0 || exactInputs.length === 0) return;
      var anyFilled = exactInputs.some(function (inp) {
        return inp.value.trim() !== "";
      });
      if (anyFilled) return;
      var totalCents = Math.round(total * 100);
      var base = Math.floor(totalCents / exactInputs.length);
      var rem = totalCents - base * exactInputs.length;
      exactInputs.forEach(function (inp, idx) {
        var cents = base + (idx < rem ? 1 : 0);
        inp.value = (cents / 100).toFixed(2);
      });
    }

    function updatePanels() {
      var mode = currentMode();
      if (mode === "exact") seedExactDefaults();
      updatePreview();
    }

    function updatePreview() {
      var mode = currentMode();
      var total = parseNum(amtInput ? amtInput.value : "");
      var cur = curSelect ? curSelect.value : "";

      if (pctPanel && mode === "percent") {
        var sum = 0;
        var valid = true;
        pctInputs.forEach(function (inp) {
          var pct = parseNum(inp.value);
          if (!Number.isFinite(pct) || pct < 0 || pct > 100) valid = false;
          else sum += pct;
          var out = pctPanel.querySelector("[data-pct-preview='" + inp.dataset.pctInput + "']");
          if (out) {
            if (Number.isFinite(total) && total > 0 && Number.isFinite(pct) && pct >= 0) {
              out.textContent = cur + " " + ((total * pct) / 100).toFixed(2);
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
        exactInputs.forEach(function (inp) {
          var v = parseNum(inp.value);
          if (!Number.isFinite(v) || v < 0) eValid = false;
          else eSum += v;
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
          } else if (Number.isFinite(total) && total > 0) {
            var eDiff = Math.round((total - eSum) * 100) / 100;
            if (eDiff === 0) {
              exactStatus.className = "split-status pos";
              exactStatus.textContent = "Total: " + cur + " " + eSum.toFixed(2) + " — Ready";
            } else {
              exactStatus.className = "split-status neg";
              exactStatus.textContent =
                "Allocated: " + cur + " " + eSum.toFixed(2) + " (" +
                (eDiff > 0 ? cur + " " + eDiff.toFixed(2) + " remaining" : cur + " " + Math.abs(eDiff).toFixed(2) + " over") + ")";
            }
          } else {
            exactStatus.className = "split-status muted";
            exactStatus.textContent = "Allocated: " + cur + " " + eSum.toFixed(2);
          }
        }
      }
    }

    radios.forEach(function (r) {
      r.addEventListener("change", updatePanels);
    });
    if (amtInput) {
      amtInput.addEventListener("input", function () {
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
    if (curSelect) curSelect.addEventListener("change", updatePreview);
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

  // -- Promoted Settle button -> pre-fill Settlement panel --
  var settleDetails = document.querySelector("[data-settle-details]");
  var settleForm = document.querySelector("[data-settle-form]");
  if (settleDetails && settleForm) {
    document.querySelectorAll("[data-settle-trigger]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        var cur = btn.getAttribute("data-currency") || "";
        var amt = btn.getAttribute("data-amount") || "";
        var debtor = btn.getAttribute("data-debtor") || "";
        var creditor = btn.getAttribute("data-creditor") || "";
        var curEl = settleForm.querySelector("select[name='currency']");
        var amtEl = settleForm.querySelector("input[name='amount']");
        var paidEl = settleForm.querySelector("select[name='paid_by']");
        var cpEl = settleForm.querySelector("select[name='counterparty']");
        var descEl = settleForm.querySelector("input[name='description']");
        if (curEl && cur) curEl.value = cur;
        if (amtEl && amt) amtEl.value = amt;
        if (paidEl && debtor) paidEl.value = debtor;
        if (cpEl && creditor) cpEl.value = creditor;
        if (descEl && !descEl.value.trim()) descEl.value = "Settlement";
        settleDetails.open = true;
        settleDetails.scrollIntoView({behavior: "smooth", block: "nearest"});
        if (amtEl) amtEl.focus();
      });
    });
  }

  // -- FX Convert button & live two-way Rate <-> Target amount sync --
  var convertDetails = document.querySelector("[data-convert-details]");
  var convertForm = document.querySelector("[data-convert-form]");
  if (convertDetails && convertForm) {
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
          "Converts " + fmtMoneyDisplay(fAmt, src) + " -> " + fmtMoneyDisplay(tAmt, dst);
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
    if (rateEl) rateEl.addEventListener("input", recalcToFromRate);
    if (toAmtEl) toAmtEl.addEventListener("input", recalcRateFromTo);
    if (fromCurEl) fromCurEl.addEventListener("change", applyAutoRate);
    if (toCurEl) toCurEl.addEventListener("change", applyAutoRate);

    document.querySelectorAll("[data-convert-trigger]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        var src = btn.getAttribute("data-currency") || "";
        var amt = btn.getAttribute("data-amount") || "";
        var dst = btn.getAttribute("data-to-currency") || (src === "EUR" ? "USD" : "EUR");
        if (fromCurEl && src) fromCurEl.value = src;
        if (toCurEl && dst) toCurEl.value = dst;
        if (fromAmtEl && amt) fromAmtEl.value = amt;
        applyAutoRate();
        convertDetails.open = true;
        convertDetails.scrollIntoView({behavior: "smooth", block: "nearest"});
        if (rateEl) rateEl.focus();
      });
    });

    updateFxPreview();
  }
})();
"""

WEB_APP_JS_CSP_HASH = (
    "'sha256-"
    + base64.b64encode(hashlib.sha256(WEB_APP_JS.encode("utf-8")).digest()).decode("ascii")
    + "'"
)

_CURRENCIES = ("EUR", "USD", "GBP", "CHF", "HKD", "JPY", "SGD", "AUD", "CAD")


def _esc(val: str) -> str:
    return html.escape(val, quote=True)


def _display_name(person_id: str, names: dict[str, str] | None = None) -> str:
    if names and person_id in names and names[person_id].strip():
        return names[person_id].strip()
    return person_id


def _short_name(person_id: str, names: dict[str, str] | None = None) -> str:
    full = _display_name(person_id, names)
    return full.split()[0] if " " in full else full


def _default_pct_strings(members: list[str]) -> dict[str, str]:
    n = len(members)
    if n == 0:
        return {}
    if 100 % n == 0:
        each = str(100 // n)
        return {m: each for m in members}
    base, rem = divmod(10000, n)
    out: dict[str, str] = {}
    for idx, m in enumerate(members):
        hundredths = base + (1 if idx < rem else 0)
        out[m] = f"{Decimal(hundredths) / Decimal(100):.2f}"
    return out


def _format_split_summary(entry: EntryRecord, names: dict[str, str] | None = None) -> str:
    if entry.kind != "expense" or not entry.shares:
        return ""
    nonzero = [s for s in entry.shares if s.share_minor > 0]
    if len(nonzero) == 1 and nonzero[0].share_minor == entry.amount_minor:
        return f"100% {_display_name(nonzero[0].person_id, names)}"
    parts: list[str] = []
    for s in nonzero:
        pct = (Decimal(s.share_minor) * Decimal(100)) / Decimal(entry.amount_minor)
        pct_str = f"{pct:.0f}%" if pct == int(pct) else f"{pct:.1f}%"
        parts.append(f"{_display_name(s.person_id, names)} {pct_str}")
    return "Split: " + ", ".join(parts)


def _amount(value: int, currency: str) -> str:
    tone = "pos" if value > 0 else ("neg" if value < 0 else "zero")
    return f'<span class="split-amt {tone}">{_esc(format_money(value, currency))}</span>'


def _balance_label(value: int) -> str:
    return "owed to you" if value > 0 else ("you owe" if value < 0 else "settled")


def _member_options(
    members: list[str],
    selected: str | None,
    names: dict[str, str] | None,
    *,
    blank_label: str | None = None,
) -> str:
    opts: list[str] = []
    if blank_label is not None:
        sel = " selected" if not selected else ""
        opts.append(f'<option value=""{sel}>{_esc(blank_label)}</option>')
    for m in members:
        sel = " selected" if m == selected else ""
        opts.append(f'<option value="{_esc(m)}"{sel}>{_esc(_display_name(m, names))}</option>')
    return "".join(opts)


def _currency_options(selected: str | None = None, extra_currencies: set[str] | None = None) -> str:
    ordered: list[str] = list(_CURRENCIES)
    if extra_currencies:
        for cur in sorted(extra_currencies):
            if cur not in ordered:
                ordered.append(cur)
    return "".join(
        f'<option value="{_esc(c)}"{" selected" if c == selected else ""}>{_esc(c)}</option>'
        for c in ordered
    )


def _page(
    title: str,
    body: str,
    *,
    person_id: str | None = None,
    names: dict[str, str] | None = None,
    notice: str = "",
    intro: str = "",
    include_script: bool = False,
) -> str:
    notice_html = f'<p role="status">{_esc(notice)}</p>' if notice else ""
    user_label = _display_name(person_id, names) if person_id else ""
    footer = (
        '<div class="split-footer">'
        f'<span class="muted">Signed in as <strong>{_esc(user_label)}</strong></span>'
        '<form method="post" action="/connections/logout">'
        '<button type="submit" class="secondary">Sign out</button></form>'
        "</div>"
        if person_id
        else ""
    )
    script_html = f"<script>{WEB_APP_JS}</script>" if include_script else ""
    return suite_page(
        title,
        f"{_EXTRA_STYLE}{notice_html}{body}{footer}{script_html}",
        intro=intro,
        login_url=_LOGIN_URL,
        suite=CURRENT_SUITE.get() if person_id else None,
    )


def render_signed_out() -> str:
    body = (
        '<section class="panel">'
        "<h2>Sign in required</h2>"
        '<p class="muted">Sign in to see your shared groups and balances.</p>'
        f'<div class="actions"><a class="button" href="{_LOGIN_URL}">Sign in</a></div>'
        "</section>"
    )
    return _page("Split", body, intro="Shared expenses and balances.")


def render_error(
    title: str,
    message: str,
    *,
    person_id: str | None = None,
    names: dict[str, str] | None = None,
) -> str:
    body = (
        '<section class="panel">'
        f'<div class="callout bad"><p>{_esc(message)}</p></div>'
        '<div class="actions"><a class="button secondary" href="/">Back to groups</a></div>'
        "</section>"
    )
    return _page(title, body, person_id=person_id, names=names)


def render_groups_page(
    person_id: str,
    groups_with_balances: list[tuple[GroupRecord, dict[str, int]]],
    *,
    names: dict[str, str] | None = None,
    notice: str = "",
    is_admin: bool = False,
) -> str:
    admin_bar = (
        '<div class="actions split-admin-bar">'
        '<a class="button" href="/groups/new">+ New group</a></div>'
        if is_admin
        else ""
    )
    if not groups_with_balances:
        content = (
            f"{admin_bar}"
            '<section class="panel">'
            '<p class="muted">You are not a member of any group yet. '
            "Ask an operator to add your person_id to a group.</p>"
            "</section>"
        )
        return _page("Your groups", content, person_id=person_id, names=names, notice=notice)

    cards: list[str] = []
    for group, balances in groups_with_balances:
        nonzero = [(cur, val) for cur, val in sorted(balances.items()) if val != 0]
        if nonzero:
            sums = "".join(
                f"<span>{_amount(val, cur)}<small>{_esc(_balance_label(val))}</small></span>"
                for cur, val in nonzero
            )
        else:
            sums = f"<span>{badge('Settled', 'ok')}</span>"
        members_str = ", ".join(_display_name(m, names) for m in group.members)
        cards.append(
            f'<a class="panel split-group" href="/groups/{_esc(group.id)}">'
            '<div class="card-head">'
            f"<div><h2>{_esc(group.name)}</h2>"
            f"<small>{_esc(members_str)}</small></div>"
            f'<div class="split-sums">{sums}</div>'
            "</div></a>"
        )
    return _page(
        "Your groups",
        admin_bar + "".join(cards),
        person_id=person_id,
        names=names,
        notice=notice,
        intro="Balances across the groups you share.",
    )


def render_new_group_page(
    person_id: str,
    csrf_token: str,
    *,
    known_people: list[tuple[str, str]],
    shared_party: tuple[str, str, tuple[str, ...]] | None = None,
    names: dict[str, str] | None = None,
    error: str = "",
) -> str:
    csrf = f'<input type="hidden" name="csrf_token" value="{_esc(csrf_token)}">'
    err_html = f'<div class="callout bad"><p>{_esc(error)}</p></div>' if error else ""

    side_html = ""
    excluded_ids: set[str] = {person_id}
    if shared_party is not None and person_id in shared_party[2]:
        party_id, party_label, _party_members = shared_party
        excluded_ids.add(party_id)
        my_label = _display_name(person_id, names)
        side_html = (
            '<div class="split-mode-group">'
            '<span class="split-mode-label">Your side</span>'
            '<div class="split-pills">'
            f'<label class="split-pill"><input type="radio" name="side" value="self" checked>'
            f"Just me ({_esc(my_label)})</label>"
            f'<label class="split-pill"><input type="radio" name="side" value="shared">'
            f"{_esc(party_label)}</label>"
            "</div></div>"
        )

    other_people = [(pid, label) for pid, label in known_people if pid not in excluded_ids]
    if other_people:
        person_checks = "".join(
            '<label class="split-pill">'
            f'<input type="checkbox" name="members" value="{_esc(pid)}">'
            f"{_esc(label)}</label>"
            for pid, label in other_people
        )
        people_html = (
            '<div class="split-mode-group">'
            '<span class="split-mode-label">Split with</span>'
            f'<div class="split-pills">{person_checks}</div>'
            "</div>"
        )
    else:
        people_html = ""

    body = (
        '<p class="split-back"><a href="/">&larr; All groups</a></p>'
        '<section class="panel"><h2>New group</h2>'
        f"{err_html}"
        f'<form class="split-form" method="post" action="/groups/new">{csrf}'
        '<label class="split-wide">Group name'
        '<input name="name" type="text" maxlength="120" required '
        'placeholder="Japan trip, Family expenses, etc."></label>'
        f"{side_html}"
        f"{people_html}"
        '<div class="split-fields">'
        + _field(
            "Add new person (optional)",
            '<input name="new_person_name" type="text" maxlength="100" placeholder="Display name">',
        )
        + _field(
            "New person ID (optional)",
            '<input name="new_person_id" type="text" maxlength="64" '
            'placeholder="Auto from name, or Pocket ID person_id">',
        )
        + "</div>"
        '<details class="split-action-details"><summary>Advanced (custom ID, delegates, export)</summary>'
        '<div class="split-fields">'
        + _field(
            "Custom group ID (optional)",
            '<input name="group_id" type="text" maxlength="64" '
            'placeholder="Auto-generated from group name">',
        )
        + _field(
            "Export owner person_id (optional)",
            '<input name="export_owner_person_id" type="text" maxlength="64" '
            'placeholder="For external ledger export">',
        )
        + "</div>"
        '<label class="split-wide">Extra delegates (optional, actor=party separated by commas)'
        '<input name="delegates" type="text" maxlength="400" '
        'placeholder="alice=household, bob=household"></label>'
        "</details>"
        '<div class="actions"><button type="submit">Create group</button></div>'
        "</form></section>"
    )
    return _page(
        "New group",
        body,
        person_id=person_id,
        names=names,
        intro="Create a shared expense group.",
    )


def _field(label: str, control: str) -> str:
    return f"<label>{_esc(label)}{control}</label>"


def _render_flag_fragments(
    entry: EntryRecord,
    gid: str,
    csrf: str,
    names: dict[str, str] | None,
) -> tuple[str, str, str]:
    """Return (flag_badge_html, flag_meta_html, flag_control_html) for an entry row."""
    eid = _esc(entry.id)
    if entry.deleted:
        return ("", "", "")

    if entry.flag_status == "open":
        flagger = _display_name(entry.flagged_by or "", names) if entry.flagged_by else "Member"
        if entry.flag_reason:
            flag_text = f"{flagger}: {entry.flag_reason}"
        else:
            flag_text = f"Flagged by {flagger}"
        flag_badge = f" {badge('Flagged', 'warn')}"
        flag_meta = f'<span class="split-flag-note">{_esc(flag_text)}</span>'
        flag_ctrl = (
            '<details class="split-inline-action"><summary>Resolve</summary>'
            f'<form method="post" action="/groups/{gid}/entries/{eid}/resolve">{csrf}'
            '<input name="resolution" type="text" maxlength="280" '
            'placeholder="Resolution note (optional)">'
            '<button type="submit" class="secondary">Resolve</button></form></details>'
        )
        return (flag_badge, flag_meta, flag_ctrl)

    resolved_meta = ""
    if entry.flag_status == "resolved" and entry.flag_resolution:
        resolver = (
            _display_name(entry.flag_resolved_by or "", names)
            if entry.flag_resolved_by
            else "Member"
        )
        parts: list[str] = []
        if entry.flag_reason:
            flagger = _display_name(entry.flagged_by or "", names) if entry.flagged_by else "Member"
            parts.append(f"<p>{_esc(flagger)}: {_esc(entry.flag_reason)}</p>")
        parts.append(f"<p>Resolved by {_esc(resolver)}: {_esc(entry.flag_resolution)}</p>")
        resolved_meta = (
            '<details class="split-resolved-note"><summary>Resolved note</summary>'
            f"{''.join(parts)}</details>"
        )

    flag_ctrl = (
        '<details class="split-inline-action"><summary>Flag</summary>'
        f'<form method="post" action="/groups/{gid}/entries/{eid}/flag">{csrf}'
        '<input name="reason" type="text" maxlength="280" '
        'placeholder="Question or note (optional)">'
        '<button type="submit" class="secondary">Flag</button></form></details>'
    )
    return ("", resolved_meta, flag_ctrl)


def _order_fx_pair(legs: list[EntryRecord]) -> tuple[EntryRecord, EntryRecord]:
    """Identify (from_leg, to_leg) deterministically from an FX conversion pair."""
    a, b = legs[0], legs[1]
    match = _FX_NOTE_RE.match(a.notes.strip())
    if match:
        src_cur = match.group(1)
        if b.currency == src_cur and a.currency != src_cur:
            return (b, a)
        return (a, b)
    return (a, b)


def _group_display_items(
    entries: list[EntryRecord],
) -> list[tuple[str, list[EntryRecord]]]:
    """Collapse entries sharing an fx_pair_id into single display items while preserving order."""
    by_pair: dict[str, list[EntryRecord]] = {}
    for e in entries:
        if e.fx_pair_id:
            by_pair.setdefault(e.fx_pair_id, []).append(e)

    seen_pairs: set[str] = set()
    items: list[tuple[str, list[EntryRecord]]] = []
    for e in entries:
        if e.fx_pair_id and len(by_pair.get(e.fx_pair_id, ())) == 2:
            if e.fx_pair_id in seen_pairs:
                continue
            seen_pairs.add(e.fx_pair_id)
            from_leg, to_leg = _order_fx_pair(by_pair[e.fx_pair_id])
            items.append(("fx", [from_leg, to_leg]))
        else:
            items.append(("single", [e]))
    return items


def render_group_detail(
    person_id: str,
    group: GroupRecord,
    balances_data: dict[str, Any],
    entries: list[EntryRecord],
    csrf_token: str,
    *,
    today_iso: str,
    acting_as: str | None = None,
    names: dict[str, str] | None = None,
    notice: str = "",
    fx_rates: dict[str, Any] | None = None,
    is_admin: bool = False,
    delegates: list[DelegateRecord] | None = None,
    known_people: list[tuple[str, str]] | None = None,
) -> str:
    gid = _esc(group.id)
    perspective = acting_as or person_id
    csrf = f'<input type="hidden" name="csrf_token" value="{_esc(csrf_token)}">'
    your_bal: dict[str, int] = balances_data["balances"]
    is_two_person = len(group.members) == 2
    other_member = [m for m in group.members if m != perspective][0] if is_two_person else ""
    extra_currencies = set(your_bal.keys())

    nonzero_balances = [(cur, val) for cur, val in sorted(your_bal.items()) if val != 0]

    if nonzero_balances:
        bal_items: list[str] = []
        for cur, val in nonzero_balances:
            plain_amt = format_minor_plain(abs(val), cur)
            if is_two_person:
                debtor = other_member if val > 0 else perspective
                creditor = perspective if val > 0 else other_member
            else:
                debtor = ""
                creditor = ""
            default_to = "USD" if cur == "EUR" else "EUR"
            actions_html = (
                '<div class="split-bal-actions">'
                f'<button type="button" class="secondary" data-settle-trigger="1" '
                f'data-currency="{_esc(cur)}" data-amount="{_esc(plain_amt)}" '
                f'data-debtor="{_esc(debtor)}" data-creditor="{_esc(creditor)}">Settle</button>'
                f'<button type="button" class="secondary" data-convert-trigger="1" '
                f'data-currency="{_esc(cur)}" data-amount="{_esc(plain_amt)}" '
                f'data-to-currency="{_esc(default_to)}">Convert</button>'
                "</div>"
            )
            bal_items.append(
                f'<div class="split-bal-item">{_amount(val, cur)}'
                f"<small>{_esc(_balance_label(val))}</small>{actions_html}</div>"
            )
        bal_html = f'<div class="split-balances">{"".join(bal_items)}</div>'
    elif your_bal:
        bal_html = '<p class="muted">All settled.</p>'
    else:
        bal_html = '<p class="muted">No active balances yet.</p>'

    # Collapse FX pairs for row rendering and flagged count
    display_items = _group_display_items(entries)
    open_flag_count = sum(
        1 for _, grp in display_items if not grp[0].deleted and grp[0].flag_status == "open"
    )
    flag_banner_html = ""
    if open_flag_count > 0:
        noun = "entry" if open_flag_count == 1 else "entries"
        flag_banner_html = (
            '<div class="callout warn" role="status">'
            f"<p><strong>{open_flag_count} flagged {noun}</strong> awaiting review.</p>"
            "</div>"
        )

    member_opts = _member_options(group.members, perspective, names)
    currency_opts = _currency_options(extra_currencies=extra_currencies)
    date_input = f'<input name="date" type="date" value="{_esc(today_iso)}" required>'
    amount_input = (
        '<input name="amount" type="text" inputmode="decimal" placeholder="125.50" required>'
    )

    equal_label = "50 / 50" if is_two_person else "Equal"
    full_pills = "".join(
        f'<label class="split-pill" title="100% owed by {_esc(_display_name(m, names))}">'
        f'<input type="radio" name="split_mode" value="full:{_esc(m)}">'
        f"100% {_esc(_short_name(m, names))}</label>"
        for m in group.members
    )
    split_pills = (
        '<div class="split-mode-group">'
        '<span class="split-mode-label">Split</span>'
        '<div class="split-pills" role="radiogroup" aria-label="Split mode">'
        f'<label class="split-pill"><input type="radio" name="split_mode" value="equal" checked>{_esc(equal_label)}</label>'
        f"{full_pills}"
        '<label class="split-pill"><input type="radio" name="split_mode" value="percent">Custom %</label>'
        '<label class="split-pill"><input type="radio" name="split_mode" value="exact">Exact</label>'
        "</div></div>"
    )

    default_pcts = _default_pct_strings(group.members)
    pct_rows = "".join(
        '<div class="split-custom-row">'
        f"<span>{_esc(_display_name(m, names))}</span>"
        '<span class="split-input-wrap">'
        f'<input name="pct_{_esc(m)}" type="text" inputmode="decimal" '
        f'value="{_esc(default_pcts[m])}" data-pct-input="{_esc(m)}" '
        f'aria-label="Percentage for {_esc(_display_name(m, names))}">'
        "<span>%</span></span>"
        f'<span class="split-preview" data-pct-preview="{_esc(m)}"></span>'
        "</div>"
        for m in group.members
    )
    exact_rows = "".join(
        '<div class="split-custom-row">'
        f"<span>{_esc(_display_name(m, names))}</span>"
        '<span class="split-input-wrap">'
        f'<input name="exact_{_esc(m)}" type="text" inputmode="decimal" '
        f'placeholder="0.00" data-exact-input="{_esc(m)}" '
        f'aria-label="Exact amount for {_esc(_display_name(m, names))}">'
        "</span>"
        f'<span class="split-preview" data-exact-preview="{_esc(m)}"></span>'
        "</div>"
        for m in group.members
    )

    # Pre-fill defaults for Settlement form
    if nonzero_balances:
        s_cur, s_val = nonzero_balances[0]
        s_amt = format_minor_plain(abs(s_val), s_cur)
        if is_two_person:
            s_paid_by = other_member if s_val > 0 else perspective
            s_counterparty = perspective if s_val > 0 else other_member
        else:
            s_paid_by = perspective
            s_counterparty = ""
    else:
        s_cur = "EUR"
        s_amt = ""
        s_paid_by = perspective
        s_counterparty = other_member if is_two_person else ""

    settle_paid_opts = _member_options(group.members, s_paid_by, names)
    settle_cp_opts = _member_options(
        group.members,
        s_counterparty,
        names,
        blank_label=None if is_two_person else "Select recipient",
    )
    settle_cur_opts = _currency_options(s_cur, extra_currencies=extra_currencies)

    settlement_panel = (
        '<details class="split-action-details" data-settle-details="1">'
        "<summary>Record a settlement</summary>"
        f'<form class="split-form" method="post" action="/groups/{gid}/entries" data-settle-form="1">{csrf}'
        '<input type="hidden" name="kind" value="settlement">'
        '<div class="split-fields">'
        + _field("Date", date_input)
        + _field(
            "Amount",
            f'<input name="amount" type="text" inputmode="decimal" value="{_esc(s_amt)}" placeholder="125.50" required>',
        )
        + _field("Currency", f'<select name="currency">{settle_cur_opts}</select>')
        + _field("Paid by", f'<select name="paid_by">{settle_paid_opts}</select>')
        + _field("Counterparty", f'<select name="counterparty">{settle_cp_opts}</select>')
        + "</div>"
        '<label class="split-wide">Description'
        '<input name="description" type="text" maxlength="500" value="Settlement" '
        'placeholder="Bank transfer, settlement, etc."></label>'
        '<div class="actions"><button type="submit">Record settlement</button></div>'
        "</form></details>"
    )

    # Pre-fill defaults for FX Convert form
    if nonzero_balances:
        fx_from_cur, fx_from_val = nonzero_balances[0]
        fx_from_amt = format_minor_plain(abs(fx_from_val), fx_from_cur)
        fx_to_cur = "USD" if fx_from_cur == "EUR" else "EUR"
    else:
        fx_from_cur = "USD"
        fx_from_amt = ""
        fx_to_cur = "EUR"

    fx_rate_str = ""
    fx_to_amt = ""
    fx_asof_text = ""
    fx_asof_cls = "split-fx-asof"
    cross = compute_cross_rate(fx_rates, fx_from_cur, fx_to_cur)
    if cross is not None:
        cross_dec, rate_date = cross
        fx_rate_str = format_fx_rate(cross_dec)
        if nonzero_balances:
            _, fx_from_val = nonzero_balances[0]
            computed_to = convert_minor_amount(abs(fx_from_val), fx_from_cur, fx_to_cur, cross_dec)
            if computed_to > 0:
                fx_to_amt = format_minor_plain(computed_to, fx_to_cur)
        if rate_date:
            stale = is_rate_stale(rate_date, today_iso)
            fx_asof_cls = "split-fx-asof warn" if stale else "split-fx-asof"
            fx_asof_text = f"Auto-filled as of {rate_date}" + (" (stale > 7 days)" if stale else "")

    fx_rates_attr = json.dumps(fx_rates, separators=(",", ":")) if fx_rates else ""
    fx_from_opts = _currency_options(fx_from_cur, extra_currencies=extra_currencies)
    fx_to_opts = _currency_options(fx_to_cur, extra_currencies=extra_currencies)

    fx_participants_html = ""
    if not is_two_person:
        fx_participants_html = _field(
            "Debtor (paid_by_from)",
            f'<select name="paid_by_from">{_member_options(group.members, perspective, names)}</select>',
        ) + _field(
            "Creditor (counterparty)",
            f'<select name="counterparty">{_member_options(group.members, "", names, blank_label="Select creditor")}</select>',
        )

    convert_panel = (
        '<details class="split-action-details" data-convert-details="1">'
        "<summary>Convert a currency balance</summary>"
        f'<form class="split-form" method="post" action="/groups/{gid}/convert" '
        f'data-convert-form="1" data-fx-rates="{_esc(fx_rates_attr)}" '
        f'data-today="{_esc(today_iso)}">{csrf}'
        '<div class="split-fields">'
        + _field("Date", date_input)
        + _field("From currency", f'<select name="from_currency">{fx_from_opts}</select>')
        + _field(
            "From amount",
            f'<input name="from_amount" type="text" inputmode="decimal" '
            f'value="{_esc(fx_from_amt)}" placeholder="100.00" required>',
        )
        + _field("To currency", f'<select name="to_currency">{fx_to_opts}</select>')
        + _field(
            "Exchange rate",
            '<div class="split-fx-rate-line">'
            f'<span>1 <span data-fx-from="1">{_esc(fx_from_cur)}</span> =</span>'
            f'<input name="rate" type="text" inputmode="decimal" value="{_esc(fx_rate_str)}" '
            'placeholder="0.9145" required>'
            f'<span data-fx-to="1">{_esc(fx_to_cur)}</span>'
            "</div>"
            f'<small class="{fx_asof_cls}" data-fx-asof="1">{_esc(fx_asof_text)}</small>',
        )
        + _field(
            "Target amount",
            f'<input name="to_amount" type="text" inputmode="decimal" '
            f'value="{_esc(fx_to_amt)}" placeholder="91.45">',
        )
        + fx_participants_html
        + "</div>"
        '<div class="split-status muted" data-fx-preview="1"></div>'
        '<label class="split-wide">Description (optional)'
        '<input name="description" type="text" maxlength="500" '
        'placeholder="FX conversion"></label>'
        '<div class="actions"><button type="submit">Convert balance</button></div>'
        "</form></details>"
    )

    opening_cp_opts = _member_options(
        group.members,
        "",
        names,
        blank_label="Auto (2-person group)" if is_two_person else "Select counterparty",
    )
    opening_details = (
        '<details class="split-action-details"><summary>Record an opening balance</summary>'
        f'<form class="split-form" method="post" action="/groups/{gid}/entries">{csrf}'
        '<input type="hidden" name="kind" value="opening">'
        '<div class="split-fields">'
        + _field("Date", date_input)
        + _field("Amount", amount_input)
        + _field("Currency", f'<select name="currency">{currency_opts}</select>')
        + _field("Paid by", f'<select name="paid_by">{member_opts}</select>')
        + _field("Counterparty", f'<select name="counterparty">{opening_cp_opts}</select>')
        + "</div>"
        '<label class="split-wide">Description'
        '<input name="description" type="text" maxlength="500" '
        'placeholder="Opening balance"></label>'
        '<div class="actions"><button type="submit" class="secondary">Record opening balance</button></div>'
        "</form></details>"
    )

    expense_form = (
        '<section class="panel"><h2>Add expense</h2>'
        f'<form class="split-form" method="post" action="/groups/{gid}/entries" data-expense-form="1">{csrf}'
        '<input type="hidden" name="kind" value="expense">'
        '<div class="split-fields-top">'
        + _field("Date", date_input)
        + _field("Amount", amount_input)
        + _field("Currency", f'<select name="currency">{currency_opts}</select>')
        + "</div>"
        f'<label class="split-wide">Paid by<select name="paid_by">{member_opts}</select></label>'
        f"{split_pills}"
        '<div class="split-panel" data-split-panel="percent">'
        '<div class="split-panel-head"><span>Split by percentage</span><span>Sum = 100%</span></div>'
        f"{pct_rows}"
        '<div class="split-status" data-pct-status="1"></div>'
        "</div>"
        '<div class="split-panel" data-split-panel="exact">'
        '<div class="split-panel-head"><span>Split by exact amount</span><span>Sum = total</span></div>'
        f"{exact_rows}"
        '<div class="split-status" data-exact-status="1"></div>'
        "</div>"
        '<label class="split-wide">Description'
        '<input name="description" type="text" maxlength="500" '
        'placeholder="Dinner, shared ticket, etc."></label>'
        '<div class="actions"><button type="submit">Record expense</button></div>'
        "</form>"
        f"{settlement_panel}"
        f"{convert_panel}"
        f"{opening_details}</section>"
    )

    entry_rows: list[str] = []
    for item_type, item_entries in display_items:
        if item_type == "fx":
            from_leg, to_leg = item_entries[0], item_entries[1]
            eid = _esc(from_leg.id)
            from_delta = from_leg.delta_for(perspective)
            to_delta = to_leg.delta_for(perspective)
            if from_leg.deleted:
                action_form = (
                    f'<form method="post" action="/groups/{gid}/entries/{eid}/undo">{csrf}'
                    '<button type="submit" class="secondary">Undo delete</button></form>'
                )
            else:
                action_form = (
                    f'<form method="post" action="/groups/{gid}/entries/{eid}/delete">{csrf}'
                    '<button type="submit" class="quiet">Delete</button></form>'
                )
            deleted_badge = f" {badge('Deleted', 'bad')}" if from_leg.deleted else ""
            flag_badge, flag_meta, flag_ctrl = _render_flag_fragments(from_leg, gid, csrf, names)
            row_class = ' class="split-deleted"' if from_leg.deleted else ""
            rate_part = f" · {_esc(from_leg.notes)}" if from_leg.notes else ""
            pair_summary = (
                f"{format_money(from_leg.amount_minor, from_leg.currency)} -> "
                f"{format_money(to_leg.amount_minor, to_leg.currency)}"
            )
            title_text = from_leg.description or f"FX conversion {pair_summary}"
            entry_rows.append(
                f"<li{row_class}>"
                '<div class="who">'
                '<div class="split-entry-title">'
                f"<b>{_esc(title_text)}</b>"
                f"{badge('FX', 'info')}{deleted_badge}{flag_badge}"
                "</div>"
                f'<small class="split-entry-meta">{_esc(from_leg.date)} · {_esc(pair_summary)}{rate_part}</small>'
                f"{flag_meta}"
                "</div>"
                '<div class="split-entry-right">'
                '<span class="split-entry-amt split-fx-deltas">'
                f"{_amount(from_delta, from_leg.currency)}"
                f"{_amount(to_delta, to_leg.currency)}"
                "</span>"
                f"{flag_ctrl}{action_form}</div></li>"
            )
        else:
            e = item_entries[0]
            eid = _esc(e.id)
            delta = e.delta_for(perspective)
            if e.deleted:
                action_form = (
                    f'<form method="post" action="/groups/{gid}/entries/{eid}/undo">{csrf}'
                    '<button type="submit" class="secondary">Undo delete</button></form>'
                )
            else:
                action_form = (
                    f'<form method="post" action="/groups/{gid}/entries/{eid}/delete">{csrf}'
                    '<button type="submit" class="quiet">Delete</button></form>'
                )
            deleted_badge = f" {badge('Deleted', 'bad')}" if e.deleted else ""
            flag_badge, flag_meta, flag_ctrl = _render_flag_fragments(e, gid, csrf, names)
            row_class = ' class="split-deleted"' if e.deleted else ""
            split_summary = _format_split_summary(e, names)
            split_part = f" · {_esc(split_summary)}" if split_summary else ""
            entry_rows.append(
                f"<li{row_class}>"
                '<div class="who">'
                '<div class="split-entry-title">'
                f"<b>{_esc(e.description or e.kind.title())}</b>"
                f"{badge(e.kind)}{deleted_badge}{flag_badge}"
                "</div>"
                f'<small class="split-entry-meta">{_esc(e.date)} · Total {_esc(format_money(e.amount_minor, e.currency))}'
                f" · Paid by {_esc(_display_name(e.paid_by, names))}{split_part}</small>"
                f"{flag_meta}"
                "</div>"
                '<div class="split-entry-right">'
                f'<span class="split-entry-amt">{_amount(delta, e.currency)}</span>'
                f"{flag_ctrl}{action_form}</div></li>"
            )

    entries_html = (
        f'<ul class="rows">{"".join(entry_rows)}</ul>'
        if entry_rows
        else '<p class="muted">No entries recorded in this group yet.</p>'
    )

    admin_settings_html = ""
    if is_admin:
        delegate_list = delegates or []
        delegate_summary = (
            ", ".join(
                f"{_display_name(d.actor_person_id, names)} → {_display_name(d.party_person_id, names)}"
                for d in delegate_list
            )
            if delegate_list
            else "None"
        )
        known_opts = '<option value="">Choose known person…</option>' + "".join(
            f'<option value="{_esc(pid)}">{_esc(label)}</option>'
            for pid, label in (known_people or [])
            if pid not in group.members
        )
        party_opts = "".join(
            f'<option value="{_esc(m)}">{_esc(_display_name(m, names))}</option>'
            for m in group.members
        )
        admin_settings_html = (
            '<section class="panel">'
            '<details class="split-action-details"><summary>Group settings (admin)</summary>'
            f'<p class="muted">Group ID: <code>{gid}</code> · Delegates: {_esc(delegate_summary)}</p>'
            f'<form class="split-form" method="post" action="/groups/{gid}/members">{csrf}'
            '<div class="split-fields">'
            + _field("Add known person", f'<select name="existing_person_id">{known_opts}</select>')
            + _field(
                "Or new display name",
                '<input name="display_name" type="text" maxlength="100" placeholder="Alex Smith">',
            )
            + _field(
                "New person ID (optional)",
                '<input name="person_id" type="text" maxlength="64" placeholder="Auto from name">',
            )
            + "</div>"
            '<div class="actions"><button type="submit" class="secondary">Add member</button></div>'
            "</form>"
            f'<form class="split-form split-admin-form" method="post" action="/groups/{gid}/delegates">{csrf}'
            '<div class="split-fields">'
            + _field(
                "Delegate person_id",
                '<input name="actor_person_id" type="text" maxlength="64" required '
                'placeholder="Pocket ID person_id">',
            )
            + _field("Acts as party", f'<select name="party_person_id">{party_opts}</select>')
            + "</div>"
            '<div class="actions"><button type="submit" class="secondary">Add delegate</button></div>'
            "</form></details></section>"
        )

    body = (
        '<p class="split-back"><a href="/">&larr; All groups</a></p>'
        f"{flag_banner_html}"
        f'<section class="panel hero"><h2>Your balance</h2>{bal_html}</section>'
        f"{expense_form}"
        f'<section class="panel"><h2>Entries</h2>{entries_html}</section>'
        f"{admin_settings_html}"
    )
    members_display = ", ".join(_display_name(m, names) for m in group.members)
    intro_text = f"Shared between {members_display}."
    if perspective != person_id:
        intro_text += f" Acting as {_display_name(perspective, names)}."
    return _page(
        group.name,
        body,
        person_id=person_id,
        names=names,
        notice=notice,
        intro=intro_text,
        include_script=True,
    )
