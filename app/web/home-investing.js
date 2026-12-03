/* 首页读取并刷新与账户页共用的已保存建议。 */
(() => {
  const status = $("investment-status");
  const headline = $("investment-headline");
  const summary = $("investment-summary");
  const time = $("investment-time");
  const refresh = $("investment-refresh");
  const ask = $("investment-ask");
  const accountLink = $("investment-account");
  const notice = $("investment-notice");
  let snapshot = null;
  let busy = false;
  let loadFailed = false;
  let refreshFailed = false;

  function showNotice(message = "") {
    notice.textContent = message;
    notice.hidden = !message;
  }

  function render() {
    const account = snapshot?.account;
    const holdings = account?.holdings?.length || 0;
    const review = snapshot?.review;
    const fresh = holdings && review && !loadFailed && !refreshFailed &&
      snapshot.review_stale === false && review.account_revision === account.revision;
    const priority = fresh ? review.priorities?.find((item) => item?.title) : null;
    const retry = loadFailed;

    accountLink.textContent = account && !holdings ? "录入持仓" : holdings ? "查看账户与依据" : "打开账户";
    accountLink.classList.toggle("quiet", !account || holdings > 0);
    refresh.hidden = !holdings && !retry;
    refresh.disabled = busy;
    refresh.textContent = busy ? "处理中…" : retry ? "重新读取" : "更新建议";
    ask.hidden = !priority;
    headline.textContent = priority?.title || "";
    headline.hidden = !headline.textContent;
    time.textContent = holdings && review?.as_of ? `生成于 ${userTime(review.as_of)}` : "";
    time.hidden = !time.textContent;

    if (loadFailed) {
      status.textContent = "账户读取失败";
      summary.textContent = "重新读取后查看已保存的持仓与建议。";
    } else if (!account) {
      status.textContent = "读取账户中";
      summary.textContent = "正在读取持仓与最近的建议…";
    } else if (!holdings) {
      status.textContent = "还没有持仓";
      summary.textContent = "录入你持有的基金和金额，就能在主页查看持仓建议。";
    } else if (!review) {
      status.textContent = `${holdings} 只基金 · 待分析`;
      summary.textContent = "更新建议，按已保存的持仓查看本次分析。";
    } else if (!fresh) {
      status.textContent = `${holdings} 只基金 · 建议待更新`;
      summary.textContent = "更新后查看基于已保存持仓和最近披露数据的建议。";
    } else {
      status.textContent = `${holdings} 只基金 · ${review.status === "ready" ? "最新建议" : "部分数据不足"}`;
      summary.textContent = priority?.summary || review.summary || "展开账户可查看基金数据和缺失信息。";
    }
  }

  async function syncAccount(update = false) {
    if (busy) return;
    busy = true;
    if (update) showNotice("正在获取基金数据并更新建议…");
    render();
    let reread = false;
    try {
      if (update) {
        const data = await api("/api/portfolio/review", {
          method: "POST",
          body: JSON.stringify({expected_revision: snapshot.account.revision}),
        });
        snapshot = {...snapshot, ...data};
        refreshFailed = false;
        showNotice(data.review_stale ? "已保存本次分析，数据时效仍需核对。" : "建议已更新。");
      } else {
        const data = await api("/api/portfolio");
        if (!Array.isArray(data.account?.holdings)) throw new Error("账户记录不完整");
        if (snapshot?.review_id !== data.review_id) refreshFailed = false;
        snapshot = data;
        loadFailed = false;
      }
    } catch (error) {
      if (update) {
        refreshFailed = true;
        showNotice(`建议未更新。${error.message}`);
        reread = error.status === 409;
      } else {
        loadFailed = true;
      }
    } finally {
      busy = false;
      render();
    }
    if (reread) await syncAccount();
  }

  refresh.addEventListener("click", () => syncAccount(!loadFailed && !!snapshot?.account.holdings.length));
  ask.addEventListener("click", () => {
    if (draftPortfolioQuestion()) showNotice();
    else if ($("chat-input").disabled) showNotice("等待主对话加载后再试。");
    else showNotice("已保留输入框中的草稿。清空后可以插入这条问题。");
  });
  window.addEventListener("focus", () => syncAccount());
  window.addEventListener("pageshow", (event) => { if (event.persisted) syncAccount(); });
  setInterval(() => {
    if (!document.hidden && snapshot?.review && snapshot.review_stale === false) syncAccount();
  }, 60000);
  syncAccount();
})();
