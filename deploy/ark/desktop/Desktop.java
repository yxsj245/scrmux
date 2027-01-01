package io.scrmux.desktop;

import android.app.Activity;
import android.content.ActivityNotFoundException;
import android.content.ComponentName;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.content.pm.ResolveInfo;
import android.content.res.Configuration;
import android.graphics.drawable.Drawable;
import android.os.Bundle;
import android.text.TextUtils;
import android.util.TypedValue;
import android.view.Display;
import android.view.Gravity;
import android.view.View;
import android.view.ViewGroup;
import android.widget.BaseAdapter;
import android.widget.GridView;
import android.widget.LinearLayout;
import android.widget.SearchView;
import android.widget.TextView;
import android.widget.Toast;

import java.util.ArrayList;
import java.util.List;
import java.util.Locale;

/** 仅作为独立虚拟屏的根任务，不接管主屏 HOME。 */
public final class Desktop extends Activity {
    private final List<ResolveInfo> apps = new ArrayList<>();
    private final List<ResolveInfo> visible = new ArrayList<>();
    private SearchView search;
    private PackageManager packages;
    private GridView grid;
    private float scale;

    private int dp(int n) { return Math.round(n * scale); }

    @Override protected void onCreate(Bundle state) {
        Configuration config = getResources().getConfiguration();
        if ((config.uiMode & Configuration.UI_MODE_NIGHT_MASK) == Configuration.UI_MODE_NIGHT_YES) {
            setTheme(android.R.style.Theme_Material_NoActionBar);
        }
        super.onCreate(state);
        if (getDisplay().getDisplayId() == Display.DEFAULT_DISPLAY) {
            finish();
            return;
        }
        packages = getPackageManager();
        // 部分客户端把帧率误填为 DPI。只放大本窗口的触控目标，不改设备密度。
        android.graphics.Rect bounds = getWindowManager().getCurrentWindowMetrics().getBounds();
        scale = Math.max(getResources().getDisplayMetrics().density, Math.min(bounds.width(), bounds.height()) / 600f);
        LinearLayout root = new LinearLayout(this);
        root.setOrientation(LinearLayout.VERTICAL);
        root.setPadding(dp(12), dp(12), dp(12), 0);
        root.setFocusableInTouchMode(true);
        search = new SearchView(this);
        search.setIconifiedByDefault(false);
        search.setQueryHint("搜索应用");
        search.setMaxWidth(Integer.MAX_VALUE);
        search.setMinimumHeight(dp(48));
        root.addView(search, -1, -2);
        grid = new GridView(this);
        grid.setColumnWidth(dp(92));
        grid.setNumColumns(GridView.AUTO_FIT);
        grid.setStretchMode(GridView.STRETCH_COLUMN_WIDTH);
        grid.setVerticalSpacing(dp(8));
        grid.setPadding(0, dp(16), 0, dp(16));
        grid.setClipToPadding(false);
        grid.setAdapter(new Apps());
        grid.setOnItemClickListener((parent, view, position, id) -> open(visible.get(position)));
        root.addView(grid, -1, -1);
        TextView empty = new TextView(this);
        empty.setText("没有匹配的应用");
        empty.setGravity(Gravity.CENTER);
        root.addView(empty, -1, -1);
        grid.setEmptyView(empty);
        search.setOnQueryTextListener(new SearchView.OnQueryTextListener() {
            public boolean onQueryTextChange(String query) { filter(query); return true; }
            public boolean onQueryTextSubmit(String query) {
                if (visible.size() == 1) open(visible.get(0));
                return true;
            }
        });
        setContentView(root);
        root.requestFocus();
    }

    @Override protected void onResume() {
        super.onResume();
        if (isFinishing()) return;
        apps.clear();
        apps.addAll(packages.queryIntentActivities(new Intent(Intent.ACTION_MAIN).addCategory(Intent.CATEGORY_LAUNCHER), 0));
        apps.sort(new ResolveInfo.DisplayNameComparator(packages));
        filter(search.getQuery().toString());
    }

    private void filter(String text) {
        String query = text.trim().toLowerCase(Locale.ROOT);
        visible.clear();
        for (ResolveInfo app : apps) {
            if (query.isEmpty() || app.loadLabel(packages).toString().toLowerCase(Locale.ROOT).contains(query)) visible.add(app);
        }
        ((Apps) grid.getAdapter()).notifyDataSetChanged();
    }

    private void open(ResolveInfo app) {
        ComponentName component = new ComponentName(app.activityInfo.packageName, app.activityInfo.name);
        try {
            // 让应用继承副屏的任务栈。普通应用显式指定非受信任的 displayId 会被系统拒绝。
            startActivity(Intent.makeMainActivity(component));
        } catch (ActivityNotFoundException | SecurityException e) {
            Toast.makeText(this, "应用已移除或不允许在副屏启动，请在主屏确认后重试", Toast.LENGTH_LONG).show();
        }
    }

    @Override public void onBackPressed() {
        if (search.getQuery().length() != 0) search.setQuery("", false);
        search.clearFocus();
        grid.setSelection(0);
    }

    private final class Apps extends BaseAdapter {
        public int getCount() { return visible.size(); }
        public ResolveInfo getItem(int i) { return visible.get(i); }
        public long getItemId(int i) { return i; }
        public View getView(int i, View recycled, ViewGroup parent) {
            TextView label = (TextView) recycled;
            if (label == null) {
                label = new TextView(Desktop.this);
                label.setGravity(Gravity.CENTER_HORIZONTAL);
                label.setPadding(dp(4), dp(8), dp(4), dp(4));
                label.setCompoundDrawablePadding(dp(8));
                label.setTextSize(TypedValue.COMPLEX_UNIT_PX, dp(14) * getResources().getConfiguration().fontScale);
                label.setLines(2);
                label.setEllipsize(TextUtils.TruncateAt.END);
            }
            ResolveInfo app = getItem(i);
            Drawable icon = app.loadIcon(packages);
            icon.setBounds(0, 0, dp(52), dp(52));
            label.setCompoundDrawables(null, icon, null, null);
            label.setText(app.loadLabel(packages));
            return label;
        }
    }
}
