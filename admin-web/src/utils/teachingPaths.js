/**
 * 教学视频的路径常量：一处定义、多处消费。
 *
 * 页面清单（`router/pageRoutes.json`）仍是「有哪些页、谁能看」的唯一来源，
 * 这里只回答「链接往哪写」。名字照 `recipePaths.js` 的先例 —— 导航、卡片、
 * 播放页的回退链接都从这里取，不在各处手写字符串（手写就会出现
 * `/workbench/kitchen/teaching?id=` 这种既不是页面清单里的路径、又会被
 * 路由判成别页的 URL）。
 */

export const TEACHING_HOME_PATH = '/workbench/kitchen/teaching'
export const TEACHING_DETAIL_PATH = '/workbench/kitchen/teaching/detail'
export const TEACHING_MANAGE_PATH = '/workbench/kitchen/teaching/manage'
export const TEACHING_STATS_PATH = '/workbench/kitchen/teaching/stats'
// 员工「我的」组里的学习清单（窄入口，不并进后勤下拉）。
export const LEARNING_HOME_PATH = '/workbench/staff/learning'

/** 员工/店长都能看的阅读面（播放页是沉浸页，仍算阅读面）。 */
export const TEACHING_READER_PATHS = [TEACHING_HOME_PATH, TEACHING_DETAIL_PATH]

export function isTeachingReaderPath(pathname) {
  return TEACHING_READER_PATHS.includes(pathname)
}

/**
 * 播放页链接：`?id=<视频 id>&v=<版本 id>`。
 * `v` 只在管理端「回看旧版本」时给 —— 员工端永远看当前版本，带 v 也不会
 * 改变观看统计（服务端按当前版本记会话）。
 */
export function teachingDetailPath(videoId, versionId) {
  const params = new URLSearchParams()
  if (videoId != null && videoId !== '') params.set('id', String(videoId))
  if (versionId != null && versionId !== '') params.set('v', String(versionId))
  const qs = params.toString()
  return qs ? `${TEACHING_DETAIL_PATH}?${qs}` : TEACHING_DETAIL_PATH
}
