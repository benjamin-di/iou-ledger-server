// The build prepends the five pairs of integer balances returned by the ledger.
const steps = [
  ["Bob sent the last €20. Record it to see which balance changes.", "Record €20", ""],
  ["Euros settled. The tickets are still in dollars. What if you submit the same payment twice?", "Try recording it again", "Bob paid you"],
  ["Possible duplicate. The ledger caught the match and left both balances unchanged.", "Delete the payment", "Recorded once"],
  ["Payment deleted. Bob owes you €20 again. The change is still in the history.", "Undo deletion", "Deleted"],
  ["Payment restored. You’re square in euros and still owe Bob US$50 for the tickets.", "Start again", "Restored"]
];
const byId = id => document.getElementById(id);
let current = 0;

function show(index) {
  current = index;
  const [eur, usd] = balances[index];
  const [message, label, action] = steps[index];
  byId("eur").textContent = "€" + eur / 100;
  byId("euro-label").textContent = eur ? "Bob owes you" : "Euros settled";
  byId("usd").textContent = "US$" + Math.abs(usd) / 100;
  byId("payment").hidden = index === 0;
  byId("payment").classList.toggle("deleted", index === 3);
  byId("action").textContent = action;
  byId("step").textContent = "Step " + (index + 1) + " of " + steps.length +
    " · " + byId("euro-label").textContent + " " + byId("eur").textContent;
  byId("message").textContent = message;
  byId("next").textContent = label;
}
byId("reset").addEventListener("click", () => show(0));
byId("next").addEventListener("click", () => show((current + 1) % steps.length));
show(0);
byId("reset").hidden = byId("next").hidden = false;
