<script>
  let {
    run = "",
    step = null,
    color = "#9ca3af",
    centered = false,
    children = null,
  } = $props();

  let hasStep = $derived(step != null);
  let hasRun = $derived(run != null && run !== "");
  let title = $derived(
    [hasStep ? `Step ${step}` : null, hasRun ? run : null]
      .filter((part) => part !== null)
      .join(" · "),
  );
</script>

<div class="media-meta" class:centered {title}>
  <span class="meta-lead">
    <span class="run-dot" style:background={color}></span>
    {#if hasStep}
      <span class="meta-step">Step {step}</span>
    {/if}
  </span>
  {#if hasStep && hasRun}
    <span class="meta-sep" aria-hidden="true">·</span>
  {/if}
  {#if hasRun}
    <span class="meta-text">{run}</span>
  {/if}
  {@render children?.()}
</div>

<style>
  .media-meta {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 1px 3px;
    min-width: 0;
    font-size: var(--text-xs, 11px);
    color: var(--body-text-color-subdued, #9ca3af);
    font-variant-numeric: tabular-nums;
  }
  .media-meta.centered {
    flex-wrap: nowrap;
    justify-content: center;
  }
  .meta-lead {
    display: flex;
    align-items: center;
    gap: 3px;
    min-width: 0;
    max-width: 100%;
  }
  .centered .meta-lead {
    flex-shrink: 0;
  }
  .run-dot {
    width: 8px;
    height: 8px;
    border-radius: 50%;
    flex-shrink: 0;
    margin: 0 2px;
  }
  .meta-step {
    min-width: 0;
    overflow-wrap: anywhere;
    font-weight: 500;
    color: var(--body-text-color, #1f2937);
  }
  .meta-sep {
    flex-shrink: 0;
  }
  .meta-text {
    flex: 1 1 3em;
    min-width: 0;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }
  .centered .meta-text {
    flex: 0 1 auto;
  }
</style>
