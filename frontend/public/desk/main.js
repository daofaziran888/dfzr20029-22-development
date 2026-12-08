import { $, api, list, action, notify } from "./client.js";
let selected;
function select(item) {
  selected = item.id;
  $("result").hidden = false;
  $("prediction").textContent =
    `${item.suggested || "证据不足，待人工复核"} · 样本相似度 ${Math.round(item.score * 100)}%`;
  $("example").textContent = item.example
    ? `相近样本：${item.example}`
    : "没有相同的文本特征";
  $("label").value = item.reviewed || item.suggested || "";
}
async function refresh() {
  const data = await api("/api/triage/recent");
  if (!$("label").options.length)
    $("label").replaceChildren(
      new Option("请选择主题", ""),
      ...data.labels.map((t) => new Option(t, t)),
    );
  list(
    data.items,
    (el, row) => {
      const text = document.createElement("p");
      text.textContent = row.text;
      const meta = document.createElement("small");
      meta.textContent = row.batch_id
        ? `编号 #${row.id} · 批次#${row.batch_id} 第${row.line_no}行`
        : `编号 #${row.id} · 单条送审`;
      const open = document.createElement("button");
      open.className = "secondary";
      open.textContent = row.reviewed
        ? `查看复核 · ${row.reviewed}`
        : `复核 · ${row.suggested || "待判断"}`;
      open.onclick = () => select(row);
      el.append(meta, text, open);
    },
    "尚无反馈。",
  );
}
action($("form"), "submit", async () => {
  const item = await api("/api/triage/predict", { text: $("message").value });
  await refresh();
  select(item);
  notify("预测已保存");
});
action($("review"), "submit", async () => {
  if (!$("label").value) throw new Error("请选择确认的主题");
  await api(`/api/triage/${selected}/review`, { label: $("label").value });
  await refresh();
  notify("复核已保存，后续判断将使用该样本");
});
refresh().catch((e) => notify(e.message, true));
