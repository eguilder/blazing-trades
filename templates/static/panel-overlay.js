"use strict";

function createPanelOverlay(onChange) {
  const dialog = document.getElementById("panel-overlay");
  const restoreButton = document.getElementById("restore-panel");
  let entry;
  function restore(restoreFocus = true) {
    if (!entry) return;
    const {anchor, panel, trigger} = entry;
    entry = undefined;
    anchor.replaceWith(panel);
    dialog.close();
    onChange(panel, false);
    if (restoreFocus && trigger.isConnected) trigger.focus();
  }
  restoreButton.addEventListener("click", () => restore());
  dialog.addEventListener("cancel", event => {
    event.preventDefault();
    restore();
  });
  return {
    open(panel, trigger, title) {
      restore(false);
      // Move the existing panel so the canvas, Plotly traces and event handlers stay attached.
      const anchor = document.createComment("panel location");
      panel.before(anchor);
      document.getElementById("overlay-content").append(panel);
      document.getElementById("overlay-title").textContent = title;
      entry = {anchor, panel, trigger};
      dialog.showModal();
      restoreButton.focus();
      onChange(panel, true);
    },
    restore,
  };
}
