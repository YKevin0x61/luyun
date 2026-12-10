<script>
function enableAppFullscreen() {
	// #ifdef APP-PLUS
	if (typeof plus === 'undefined') {
		return
	}
	try {
		plus.navigator.setFullscreen(true)
		if (plus.os.name === 'Android') {
			const main = plus.android.runtimeMainActivity()
			const WindowManager = plus.android.importClass('android.view.WindowManager')
			const View = plus.android.importClass('android.view.View')
			const window = main.getWindow()
			window.setFlags(
				WindowManager.LayoutParams.FLAG_FULLSCREEN,
				WindowManager.LayoutParams.FLAG_FULLSCREEN
			)
			const decorView = window.getDecorView()
			decorView.setSystemUiVisibility(
				View.SYSTEM_UI_FLAG_FULLSCREEN
				| View.SYSTEM_UI_FLAG_LAYOUT_FULLSCREEN
				| View.SYSTEM_UI_FLAG_LAYOUT_STABLE
				| View.SYSTEM_UI_FLAG_IMMERSIVE_STICKY
			)
		}
	} catch (error) {
		console.error('[全屏] 设置失败:', error)
	}
	// #endif
}

export default {
	onLaunch() {
		enableAppFullscreen()
	},
	onShow() {
		enableAppFullscreen()
	}
}
</script>

<style>
	/* Light ops console tokens — shared Hub / Settings visual language */
	/* B 方向「温暖亲和」：与 Flutter App 同一套奶油橙 / 暖白 / 圆角语言。 */
	page {
		--ops-bg: #FBE6DE;
		--ops-surface: #ffffff;
		--ops-ink: #111820;
		--ops-muted: #475463;
		--ops-line: #e3eaf2;
		--ops-accent: #cc3e16;
		--ops-accent-soft: #fbe6de;
		--ops-ok: #137167;
		--ops-ok-soft: #dff3ee;
		--ops-warn: #a86600;
		--ops-danger: #b83a2a;
		--ops-danger-soft: #fbe3de;
		--ops-shadow: 0 1px 2px rgba(17, 24, 32, 0.05), 0 10px 28px rgba(17, 24, 32, 0.07);
		--ops-radius: 18px;
		--ops-font: "Noto Sans SC", "PingFang SC", "HarmonyOS Sans SC", "Microsoft YaHei", sans-serif;
		font-family: var(--ops-font);
		color: var(--ops-ink);
		background-color: var(--ops-bg);
	}
</style>
