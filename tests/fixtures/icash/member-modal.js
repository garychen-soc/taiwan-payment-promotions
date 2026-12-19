// 存放優惠資料
let benefitsData = [];

// 載入優惠資料 JSON
fetch("./memberbenefits-data.json?v=20260326")
  .then((res) => res.json())
  .then((data) => {
    benefitsData = data;
  })
  .catch((err) => {
    console.error("優惠資料載入失敗", err);
  });

// 取得共用 Modal 元素
const modal = document.getElementById("benefitModal");

// 當使用者點擊「優惠詳情」按鈕時
modal.addEventListener("show.bs.modal", function (event) {
  const button = event.relatedTarget;
  const id = button?.getAttribute("data-id");
  const titleEl = modal.querySelector(".modal-title");
  const wrapper = modal.querySelector(".modal-content-wrapper");

  // 尚未載入或沒有 ID
  if (!benefitsData.length || !id) {
    titleEl.textContent = "資料載入中";
    wrapper.textContent = "";
    return;
  }

  // 找出對應的資料
  const data = benefitsData.find((item) => item.id === id);

  if (!data) {
    titleEl.textContent = "找不到優惠資料";
    wrapper.textContent = "";
    return;
  }

  // 設定標題
  titleEl.textContent = data.title;

  // 清空舊內容
  wrapper.textContent = "";

  // 通用 Renderer
  renderContent(data.content, wrapper);
});

// ===== 通用 Renderer =====
function renderContent(contentArray, wrapper) {
  if (!Array.isArray(contentArray)) return;

  const urlRegex = /(https?:\/\/[^\s]+)/g;

  contentArray.forEach((item) => {
    switch (item.type) {
      // 文字
      case "text":
        const p = document.createElement("p");
        p.classList.add("modal-content-text");

        if (item.value.match(urlRegex)) {
          // 自動轉連結
          const parts = item.value.split(urlRegex);
          parts.forEach((part) => {
            if (part.match(urlRegex)) {
              const a = document.createElement("a");
              a.href = part;
              a.textContent = part;
              a.target = "_blank";
              a.rel = "noopener noreferrer";
              a.classList.add("modal-link");
              p.appendChild(a);
            } else {
              p.appendChild(document.createTextNode(part));
            }
          });
        } else {
          p.textContent = item.value;
        }

        wrapper.appendChild(p);
        break;

      // 圖片
      case "image":
        const img = document.createElement("img");
        img.src = item.src;
        img.alt = item.alt || "";
        img.classList.add("modal-image");
        wrapper.appendChild(img);
        break;

      // 連結
      case "link":
        const a = document.createElement("a");
        a.href = item.href;
        a.textContent = item.label || item.href;
        a.target = "_blank";
        a.rel = "noopener noreferrer";
        a.classList.add("modal-link");
        wrapper.appendChild(a);
        break;

      // 標題
      case "heading":
        const h = document.createElement(`h${item.level || 3}`);
        h.textContent = item.value;
        wrapper.appendChild(h);
        break;

      // 清單
      case "list":
        const ul = document.createElement("ul");
        item.items.forEach((liText) => {
          const li = document.createElement("li");
          li.textContent = liText;
          ul.appendChild(li);
        });
        wrapper.appendChild(ul);
        break;

      default:
        console.warn("未支援的 content type:", item.type);
    }
  });
}
