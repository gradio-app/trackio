# Manage Projects

## Organizing Your Plots

The dashboard will automatically organize your metrics based on how you name them. It recursively groups metrics according to the `"/"` in their names. For example, if you log the following metrics:

```py
trackio.log({"train/loss": 0.5, "train/accuracy": 0.8, "val/loss": 0.6, "val/accuracy": 0.75})
```

The dashboard will automatically create two groups of plots: `"train"` and `"val"`, each containing the `"loss"` and `"accuracy"` plots.

<iframe 
    src="https://trackio-documentation.hf.space/?project=organize-your-plots&sidebar=hidden" 
    style="width: 100%; border:0;" 
    height="630" 
    style="border:0;">
</iframe>

## Filtering Runs

The sidebar of the **Runs** page has two filters that narrow down which runs are listed:

* **Run Filter** matches run names against a regular expression, for example `baseline|exp-.*|v2`.
* **Config filters** matches runs by the configuration passed to [`init`]. Click **Config filters** to open the editor, then add conditions made of a config key, an operator (`=`, `!=`, `>`, `>=`, `<`, `<=`, or `contains`), and a value. Keys of nested configs are listed as dotted paths such as `optimizer.lr`.

Conditions in the same group are combined with **AND** (add one with **+ AND**), and groups are combined with **OR** (add one with **+ OR group**), so a run is kept when it satisfies every condition of at least one group. A run that does not have a key never matches a condition on that key, and `>`, `>=`, `<`, and `<=` only match numeric config values. Click **Apply filters** to apply your changes, or **Clear** to remove all config filters.

Both filters stay active when you switch to another page of the same project, so the Metrics, System Metrics, and Media & Tables pages only show the runs that match. You can also set them from the URL with the `run_filter` and `config_filter` query parameters (see [Embedding a Trackio Dashboard](deploy_embed.md#embedding-a-trackio-dashboard)).

## Comparing Run Configurations

To see how the selected runs differ, check **Show run comparer** under **Display Settings** in the sidebar of the **Metrics** or **System Metrics** page. The **Run comparer** panel appears above the plots as a table with one column per selected run (up to the first 10) and one row per config key. Nested configs are flattened into dotted keys such as `optimizer.lr`, and a **Metadata** section lists when each run was created, its group, and its username.

Rows whose values differ between runs are highlighted. Check **Diff only** to hide the rows that are identical across runs, and use **Search keys** to find a specific key. Hover over a value and click the copy button to copy it in full.

## Renaming and Deleting Runs

The **Runs** page lists every run in the project. Use the pencil and trash buttons in the **Actions** column to rename or delete a single run. To delete several runs at once, tick their checkboxes (the checkbox in the table header selects every run currently listed, which combines well with the filters above) and click **Delete selected**. Deleting runs cannot be undone.

Renaming and deleting runs requires write access to the dashboard:

* **Local and self-hosted dashboards:** open the dashboard with the write-access URL that `trackio show` prints (it contains a `write_token` query parameter), or paste the token into the **Write Token** field on the **Settings** page. The token is saved in your browser's local storage, so you only need to enter it once per browser.
* **Dashboards on Hugging Face Spaces:** click **Sign in with Hugging Face** at the bottom of the sidebar. You can rename and delete runs if you own the Space or, for a Space owned by an organization, if you are a member of that organization with the `write` or `admin` role.

Scripts that call the `/api/delete_run` and `/api/rename_run` endpoints of a Space directly can authenticate by sending a Hugging Face token with write access to the Space in an `Authorization: Bearer <token>` header. You can also delete and move runs from Python, see [Python API for Managing Runs](python_api.md).
