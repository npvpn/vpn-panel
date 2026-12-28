function observeInstallAppLayout(container) {
    if (!window.matchMedia || !window.ResizeObserver) return () => {};

    const mobile = window.matchMedia('(width < 640px)');
    const inlineAttribute = 'data-app-actions-inline';
    const update = () => {
        const rows = [...container.querySelectorAll('[data-app-row]')];
        const actions = rows.map(row => row.querySelector(':scope > [data-app-actions]'));
        const canTryInline = mobile.matches && actions.length > 0 && actions.every(
            group => group && [...group.children].filter(control => control.getClientRects().length > 0).length === 1
        );
        container.toggleAttribute(inlineAttribute, canTryInline);
        if (!canTryInline) return;

        // Сначала примеряем ряд ко всем строкам, затем оставляем один режим для всей карточки.
        const allFit = actions.every((group, index) => {
            const identity = rows[index].firstElementChild;
            return identity && group.getBoundingClientRect().top < identity.getBoundingClientRect().bottom;
        });
        container.toggleAttribute(inlineAttribute, allFit);
    };

    let lastWidth;
    const resize = new ResizeObserver(([entry]) => {
        if (entry.contentRect.width === lastWidth) return;
        lastWidth = entry.contentRect.width;
        update();
    });
    resize.observe(container);

    const mutation = new MutationObserver(update);
    mutation.observe(container, {
        subtree: true,
        childList: true,
        characterData: true,
        attributes: true,
        attributeFilter: ['hidden', 'style'],
    });
    mobile.addEventListener('change', update);
    document.fonts?.addEventListener('loadingdone', update);
    update();

    return () => {
        resize.disconnect();
        mutation.disconnect();
        mobile.removeEventListener('change', update);
        document.fonts?.removeEventListener('loadingdone', update);
    };
}

document.addEventListener('alpine:init', () => {
    Alpine.data('installAppLayout', () => ({
        init() {
            this.stopObserving = observeInstallAppLayout(this.$el);
        },
        destroy() {
            this.stopObserving?.();
        },
    }));
});
