/** Poll only the attempts observed by the currently mounted view. */
export function attemptSubscription(api, alive, onUpdate, onError) {
  const active = new Set(["running", "pending", "cancelling"]);
  let generation = 0;
  let timer;

  function stop() {
    generation++;
    clearTimeout(timer);
  }

  function watch(attemptIds) {
    stop();
    const ids = [...new Set(attemptIds)];
    if (!ids.length) return;
    const subscribed = generation;
    async function poll() {
      if (!alive() || subscribed !== generation) return;
      try {
        const receipts = await Promise.all(ids.map(id => api("/api/research/attempts/" + encodeURIComponent(id))));
        if (!alive() || subscribed !== generation) return;
        if (receipts.some(receipt => !active.has(receipt.status))) {
          await onUpdate();
          return;
        }
      } catch (error) {
        if (!alive() || subscribed !== generation) return;
        onError(error);
      }
      timer = setTimeout(poll, 1500);
    }
    timer = setTimeout(poll, 1500);
  }
  return { watch, stop };
}
