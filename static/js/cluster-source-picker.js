(function () {
  "use strict";
  document.querySelectorAll("[data-ocvs-topology-editor]").forEach((editor) => {
    const cards = Array.from(editor.querySelectorAll(".target-cluster-card")).map((card) => {
      const select = card.querySelector('select[multiple][name*="_target_sources_"]');
      return {
        enabled: card.querySelector('input[type="checkbox"][name*="_target_enabled_"]'),
        select,
        options: select ? Array.from(select.options) : [],
      };
    }).filter((card) => card.select);

    function syncSources() {
      // Keep old duplicate selections visible so users can resolve them explicitly.
      const selections = cards.map((card) => new Set(
        card.options.filter((option) => option.selected).map((option) => option.value),
      ));
      cards.forEach((card, index) => {
        const usedElsewhere = new Set();
        cards.forEach((other, otherIndex) => {
          if (otherIndex !== index && other.enabled?.checked) {
            selections[otherIndex].forEach((value) => usedElsewhere.add(value));
          }
        });
        card.options.forEach((option) => {
          const ownSelection = selections[index].has(option.value);
          if (ownSelection || !usedElsewhere.has(option.value)) {
            card.select.appendChild(option);
            option.selected = ownSelection;
          } else {
            option.remove();
          }
        });
        const duplicate = card.enabled?.checked
          && Array.from(selections[index]).some((value) => usedElsewhere.has(value));
        card.select.setCustomValidity(duplicate
          ? "This source cluster is assigned to another enabled target. Keep it in one target only."
          : "");
      });
    }
    cards.forEach((card) => {
      card.select.addEventListener("change", syncSources);
      card.enabled?.addEventListener("change", syncSources);
    });
    syncSources();
  });
})();
