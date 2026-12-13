<script setup>
/**
 * 员工手机端的「我的」页（信息架构重排第二层，2026-10-19）。
 *
 * **这一页不再承担「今天」**：工作台首页（`/workbench`）的员工档已经回答「我今天在哪」
 * （我的班 + 请假/换班入口 + 卫生卡 + 两个数字），底栏「我的」这一格点进来就是这里。
 * 所以「我的班」整块（班次大字 / 副行 / 请假·换班·整月三颗按钮）从这一页删掉，只在页头
 * 右手保留「整月 ›」；内容按身份重排：
 *   待你回应（别人找我换班 + 我的申请）→ 成绩 → 我的资料 → 你能做的事。
 *
 * 数据三条，各拉各的（都是员工自己的 cookie，接口上没有 `employee_id` 可填）：
 *   · `GET|POST|DELETE /api/scheduling/me/requests`：我的申请与「别人问我换班」；
 *   · `GET /api/hygiene/staff/me`：我的资料（姓名 / 手机号 / 当天的区与班次 / 能力开关 /
 *     健康证状态 / 两个钟点）——「我的资料」与「你能做的事」都吃这一条；
 *   · `GET /api/hygiene/staff/me/stats`：近 7 天成绩。
 * 发起请假 / 换班仍只在月历那一天的操作单里（`StaffDaySheet`）；工作台首页那两个入口
 * 用 `?act=leave|swap&date=<营业日>` 落到这一页，这一页只负责**转进月历那一天**
 * （见 `forwardDayAction`），不在这里摆第二套表单。整屏没有钟点（班次没有起止时刻）。
 */
import { computed, nextTick, onMounted, onUnmounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import ConfirmDialog from '../../components/admin/ConfirmDialog.vue'
import LuyunDatePicker from '../../components/ui/LuyunDatePicker.vue'
import { workbenchDocumentTitle } from '../../utils/workbenchCopy'
import { useNudgePull } from '../../composables/useNudgePull'
import { ADMIN_CAP_STAFF_DEFS, hasCap } from '../../utils/adminCaps'
import { hygieneShiftLabel } from '../../utils/hygieneCopy'
import { staffRequest } from '../../utils/hygieneStaff'
import { actFromQuery, dateFromQuery } from '../../utils/staffDayActions'
import { shiftClock } from '../../utils/hygieneWorkFlow'
import { canCancel, incomingLine, requestLine } from '../../utils/leaveRequest'
import { loginRedirectTarget } from '../../utils/loginNext'
import { birthdayText } from '../../utils/birthdayReminder'
import { monthText } from '../../utils/seniorityReminder'
import { PURCHASE_HOME_PATH } from '../../utils/purchasePaths.js'
import { TRAINING_STAFF_HOME_PATH } from '../../utils/trainingPaths.js'
import { formatMinutes } from '../../utils/trainingFormat.js'
import { employeeTitle } from '../../utils/employeeTitle'

const router = useRouter()
const route = useRoute()
// 动作回执（撤回了 / 回应了）：落在「待你回应」小节里，不占页面顶部。
const note = ref('')

// 我的申请（票 08 请假、票 09 换班）与「别人问我换班」的待回应清单。
//
// **发起那一步不在这页**（票 15）：请假与换班都收进了排班月历 —— 员工在月历上点某一天，
// 就在那一天的操作单里办（`StaffDaySheet`：日期就是那个格子，换班的人在**那天在班的
// 名单**里点）。这一页保留的是结果与回应：我的申请到哪一步、能撤回的就地撤回，别人找我
// 的当场回话 —— 首页是员工登录后的落点，这两件事必须一眼看得见，多一次跳转就成了
// 「不知道有人找我」。那两颗按钮带着 `?date=&act=` 跳到月历的同一天，不在这里再摆一张表单。
const requests = ref([])
const requestsError = ref('')
// 进页面那次申请列表没读出来（`loadRequests(true)`）：换班那张卡是「有才显示」的，
// 读失败时它整块不在，员工只会以为没人找他换班、也没人等他回应。这一位就是给那种
// 情况留的一句话 + 一个重试按钮（页面上没别的重来路径，只有整页刷新）。
const requestsUnread = ref(false)
// 撤回与回应各有一个在飞的请求（同一时刻只放一个动作过去）。
const leaveBusy = ref(false)
const swapBusy = ref(false)
const incoming = ref([])

// 「我的」那一块（从卫生页的「我」搬来，界面与逻辑在文件后半段）的**数据**：都跟着
// `loadHygiene` 那条 `/api/hygiene/staff/me` 一起下来 —— `staffMe` 就是那份 employee
// （姓名 / 手机号 / 职位 / 当天的区与班次，外加「你能做的事」那张卡要的 `admin_caps`），
// `deepClock` 是专项的钟点、`dailyClocks` 是日常那几档钟点（"完整资料"里"本班日常截止"
// 那一行用）。三条都是**同一个响应**，不再为「我的」多发一条请求。
const staffMe = ref(null)
const deepClock = ref(null)
const dailyClocks = ref(null)

// 「你能做的事」能力卡（票 01 / ADR 0093）的数据：十八项开关里**员工端真有执行点**的那十一项
// （`ADMIN_CAP_STAFF_DEFS` 与后端 `STAFF_SIDE_CAPABILITIES` 同义），逐项标出开了没有。
// 判据一律看 `admin_caps` —— `permission` 只是显示用的标签（真机走查 S10：标签写着
// 「管理员」而一项开关都没给是合法状态），拿标签判会放行没给的那件事。
// 只读的七项**不进这张卡**：它们对应的是超级管理员在电脑端的活，员工端仍无入口，
// 画出来就是"勾了不生效"那类缺陷的另一面。
const staffCaps = computed(() => ADMIN_CAP_STAFF_DEFS.map((item) => ({
  ...item,
  granted: hasCap(staffMe.value && staffMe.value.admin_caps, item.key),
})))
const staffCapCount = computed(() => staffCaps.value.filter((item) => item.granted).length)

// 能力 → 落点（§12 第 1 条裁定：能力卡计**员工端有执行点的每一项**，今天十一项；三项在「卫生」页、
// `schedule` 在人事组，`wastage` / `purchase` 在后勤组；2026-11-10 新增的 `prep_review` / `recipe_qr`
// 落到后勤组两个只读页；2026-11-11 的任务管理落到「我的任务」；厨房采购落到后勤组下单页；
// 2026-12-12 的 `sellout` 落到备货计划「状态」页）。
// 加班与补钟审批 2026-11-03 并进了 `schedule`，「加班与补钟」页仍在 `/workbench/staff/overtime`，
// 但能力卡上不再单独占一项 —— 它的落点跟着人事管理走。
// 落点写在数据旁边，而不是页尾一句概括句 —— 那种句子在一项能力多出来之后就会变成假话。
// 2026-10-14 加的两项：`schedule` 落到人事组的月历（管理端那一面，员工会话 + 能力即可进），
// `wastage` 落到后勤组的损耗分析（同上）。两页都是 `audience: admin` + `staffCap`。
// 「今天会用到」这几项里，卫生三项（日常验收 / 专项验收 / 整改单）今天就会真用上；
// 其余（排班 / 考勤、损耗）是隔天的事。分组只影响默认折叠哪几行，不改开关判据。
const CAP_TODAY_KEYS = ['daily_review', 'deep_review', 'fix']
const capsExpanded = ref(false)
const capsToday = computed(() => staffCaps.value.filter((item) => CAP_TODAY_KEYS.includes(item.key)))
const capsOther = computed(() => staffCaps.value.filter((item) => !CAP_TODAY_KEYS.includes(item.key)))

const CAP_ROUTES = {
  daily_review: '/workbench/staff/clean',
  deep_review: '/workbench/staff/clean',
  fix: '/workbench/staff/clean',
  schedule: '/workbench/hr/scheduling',
  wastage: '/workbench/kitchen/loss',
  purchase: PURCHASE_HOME_PATH,
  prep_review: '/workbench/kitchen/prep-plan/review',
  sellout: '/workbench/kitchen/prep-plan/status',
  recipe_qr: '/workbench/kitchen/recipe/qr',
  task: '/workbench/staff/tasks',
}

// 健康证到期（一行提示，只在临期 / 过期时渲染）：文案里**不带日期** —— 日期在下面
// 「我的」那两行里，同一件事不说两遍。数据来自 `/api/hygiene/staff/me` 的
// `health_cert_state`（服务端按北京时自然日算，前端不做日期算术）。
const healthCertAlert = computed(() => {
  const state = staffMe.value && staffMe.value.health_cert_state
  if (state === 'soon') return '健康证快到期，请尽快办理'
  if (state === 'expired') return '健康证已过期，请尽快办理'
  return ''
})
const healthCertTone = computed(() => (
  (staffMe.value && staffMe.value.health_cert_state) === 'soon' ? 'is-soon' : ''
))

// 更新健康证（2026-11，工作台未落地项）：横条上的「更新健康证」开这个页内弹层。
// 员工只能改**新证到期日**，办理日期由服务端反推落库（花名册读的仍是那一列）；
// 没有核验流 —— 保存后管理员能看到新日期，但没人核对实体证（报告里写明这个边界）。
const healthCertOpen = ref(false)
const healthCertExpires = ref('')
const healthCertNote = ref('')
const healthCertSaving = ref(false)
const healthCertError = ref('')

// 北京时自然日（YYYY-MM-DD）：日期选择器的下限 + 提交前的一次本地说法。
// 真正的校验在服务端（`accounts.today()`，同一时区）；这里只用 Intl，不做日期算术。
function todayInChina() {
  return new Intl.DateTimeFormat('en-CA', { timeZone: 'Asia/Shanghai' }).format(new Date())
}

function openHealthCert() {
  healthCertExpires.value = ''
  healthCertNote.value = ''
  healthCertError.value = ''
  healthCertOpen.value = true
}

function closeHealthCert() {
  if (healthCertSaving.value) return
  healthCertOpen.value = false
}

async function saveHealthCert() {
  if (healthCertSaving.value) return
  const expiresOn = healthCertExpires.value
  if (!expiresOn) {
    healthCertError.value = '请选择新的健康证到期日'
    return
  }
  if (expiresOn < todayInChina()) {
    healthCertError.value = '新的健康证到期日不能早于今天'
    return
  }
  healthCertSaving.value = true
  healthCertError.value = ''
  try {
    const data = await staffRequest('/api/hygiene/staff/me/health-cert', {
      method: 'PATCH',
      body: {
        expires_on: expiresOn,
        note: healthCertNote.value.trim() || undefined,
      },
    })
    staffMe.value = { ...staffMe.value, ...(data.employee || {}) }
    healthCertOpen.value = false
    profileFlash.value = `健康证已更新，有效期至 ${(data.employee || {}).health_cert_expires_on || expiresOn}`
  } catch (err) {
    if (err.status === 401) {
      leaveForStaffLogin()
      return
    }
    healthCertError.value = err.message || '保存健康证失败'
  } finally {
    healthCertSaving.value = false
  }
}

// 工龄奖（票 05，`docs/adr/0101`）：档位是档案里落库的那一栏（超管在花名册 / 人事提醒里
// 维护），下次调整月是服务端按入职日期派生的 —— 前端不做日期算术，月份只做「2027-09 →
// 2027 年 9 月」这一层翻译（`utils/seniorityReminder.js`，与提醒页同一份）。没调过时
// 说「未调整」而不是 0 元：这个人的工龄奖是空着，不是零。
const seniorityText = computed(() => {
  const value = staffMe.value && staffMe.value.seniority_bonus
  return value === null || value === undefined ? '未调整' : `${value} 元/月`
})
const seniorityNextText = computed(() => {
  const me = staffMe.value
  if (!me || !me.hire_date) return ''
  const month = monthText(me.seniority_next_adjust_month)
  return month ? `${month}调整` : '已封顶'
})

// 「我的成绩」（2026-10-05 用户裁定）：近 7 天的次数（一次通过 / 被驳回 / 实拍）+ 被驳回的原因分布
//
// **为什么放这一页**：员工端原来只有「今天要做什么」——惩罚（驳回、红黑榜）看得见，
// 正反馈一点没有，人会躲着这个系统用。这一页是员工**登录后的落点**（`/login` 的员工栏
// 就落在这儿，见 `utils/loginNext.js`），休假的、当天没排到班的日子照样打得开；卫生页
// `/workbench/staff/clean` 只有"今天有活"的时候才会被点开 —— 恰恰是那些被驳回过、最该看
// 一眼自己成绩的人，那天可能压根没有活干，也就永远看不到这张卡。成绩记的是**验收之后**
// 的结果，不是交照片那一刻，也不需要贴着取景框才有意义。
// 卡的位置在卫生卡与「我的」之间：这一页的读序是"今天上不上班 → 今天的活 → 我干得
// 怎么样 → 账号设置"，成绩属于第三段，而「我的」那张是设置（不是活）。
const SCORE_DAYS = 7
const score = ref({
  state: 'loading', // loading | ready | error
  error: '',
  // `passRate === null` = 这段时间**一次都没交过活**（服务端就用 null 表示"没有分母"）。
  // 它与 `0` 是两件事：0% 是"交了全被驳"，null 是"还没开始"。界面上必须分开（见模板里
  // 那个分支）—— 给新人看 0%，他只会以为自己已经被扣分了，那正是这张卡要治的毛病。
  passRate: null,
  firstPass: 0,
  rejected: 0,
  reasons: [],
  days: SCORE_DAYS,
})

// 我的学习（2026-11-29 教学视频）：窄卡只报两件事 —— 本月学完几条、还欠几条。
// 教学视频是资料库，不是指派任务（spec §5 本期不做指派 / 催学 / 到期提醒），所以这里
// 不进「待你回应」、不亮红灯，员工翻到「我的」才看见自己的进度。`hidden` 是管理端身份
// 打开这一页时服务端回的 `employee: false`（没有 employee_id，不计入员工数据）。
const learning = ref({
  state: 'loading', // loading | ready | error | hidden
  active: 0,
  completed: 0,
  overdue: 0,
  minutes: 0,
  items: [],
})

// 本班日常的截止钟点（「完整资料」里"本班日常截止"那一行）：班次是自己那份资料的
// `shift`，钟点来自同一条响应里的 `daily_clocks` —— 两者都随下面的 `loadHygiene` 下来，
// 这一页不再为它另发请求（原先那个 52px 的「日常 n/m」随卫生那一块搬去了工作台首页）。
const hygieneDue = computed(() => shiftClock(
  staffMe.value && staffMe.value.shift,
  dailyClocks.value,
))

// 撤回与「拒绝」不可逆（服务端状态机只往前走：撤回要重提、拒绝对对方就是「没同意」），
// 手机上一误触没有回头路 —— 两个都先过确认框。同仓库对不可逆动作一律这么办（店长驳回、
// 删班次、卫生端那几处）。**同意不弹框**：点了之后还有店长那道闸，跟店长端「批准不弹、
// 驳回弹」同一个口径 —— 三个都拦一道就成了每次都要多点一下。
const cancelTarget = ref(null)
const answerTarget = ref(null) // { card, agree }


// 成绩面板的灯：读不出来 = 坏；有驳回过 = 提醒；正常有数据 = 好；还没开始 = 中性。
const scoreLed = computed(() => {
  if (score.value.state === 'error') return 'bad'
  if (score.value.state !== 'ready') return 'idle'
  if (score.value.rejected > 0) return 'warn'
  return score.value.passRate === null ? 'idle' : 'ok'
})

// 会话没了（换了手机、店里停了账号、cookie 过期）：回员工登录，回来还是这一页。
// 票 03 起员工登录页就是 `/login` 的员工栏（`?next=` 落在员工端前缀内时面板会强制
// 开员工栏）；跟卫生首页同一个走法（`leaveForStaffLogin`）：把当前地址整个带过去。
// 落点算在 `loginRedirectTarget` 一处（票 12 收的 O2）：页面上并发的几个请求会各拿一个
// 401 各自调到这里，**已经在登录页上时它返回 null** —— 不返回的话第二个 401 会把
// 「已经是登录页的当前地址」再包一层，`?next=` 里的目标当场作废。
function leaveForStaffLogin() {
  const target = loginRedirectTarget(router.currentRoute.value)
  if (target) router.replace(target)
}

/** 工作台首页「我的班」副行那两个入口（请假 / 换班）直接落到这一页的地址：
 *  `/workbench/staff/today?act=leave|swap&date=<营业日>`。这一页**没有表单**（发起只在月历
 *  那一天的操作单里，票 15 收的口子），所以这里只负责把它转进月历并打开那一天 ——
 *  一次点击到操作单，且不在这两处各摆一套表单。没有 `act` 就照常渲染本页。 */
function forwardDayAction() {
  const act = actFromQuery(route.query)
  if (!act) return false
  const date = dateFromQuery(route.query)
  router.replace({
    path: '/workbench/staff/month',
    query: date ? { date, act } : { act },
  })
  return true
}

/** 读自己提过的申请（请假 + 换班）与「别人问我换班」的那几条。
 *
 *  `quiet` 是进页面那一次用的：员工只是来看今天上不上班，申请列表读不出来
 *  （比如管理员还没应用 0008 / 0009）不该在首页顶一行红字 —— 真要提的时候表单里会说。
 *  但**不能装作「没有人等你回应」**：立一个 `requestsUnread` 的牌子，页面上留一句
 *  能点重试的话（不然那张换班卡就是静默消失的）。
 */
async function loadRequests(quiet = false) {
  try {
    const data = await staffRequest('/api/scheduling/me/requests')
    requests.value = data.requests || []
    incoming.value = data.incoming || []
    requestsError.value = ''
    requestsUnread.value = false
  } catch (err) {
    if (err.status === 401) {
      leaveForStaffLogin()
      return
    }
    if (!quiet) requestsError.value = err.message || '你的申请读不出来'
    if (quiet) requestsUnread.value = true
  }
}

async function cancelLeave(request) {
  if (leaveBusy.value) return
  leaveBusy.value = true
  requestsError.value = ''
  let failure = ''
  try {
    await staffRequest(`/api/scheduling/me/requests/${request.id}`, { method: 'DELETE' })
    note.value = '撤回了'
  } catch (err) {
    if (err.status === 401) {
      leaveForStaffLogin()
      return
    }
    failure = err.message || '没撤成'
  } finally {
    leaveBusy.value = false
    // 撤没撤成都要重读一次：店长可能刚批了/驳了（那这条就撤不动了），
    // 页面上留一条已经不存在的申请比报错更糟。
    await loadRequests(true)
    // 「没撤成」那句话留到重读**之后**再说：`loadRequests` 读成功时会把 `requestsError`
    // 清空（那是给「读不出来」用的），先说等于当场抹掉 —— 员工点了撤回看到界面什么都
    // 没变，会以为撤回了。服务端那句「已经处理过了」也就一起丢了。
    if (failure) requestsError.value = failure
  }
}

/** 别人问我换班：同意 / 拒绝（票 09 的验收 2）。
 *
 *  同意之后这条才进店长待办；拒绝就到此为止 —— 两种走法都由服务端说了算，
 *  这一页只把结果说回给人听，然后重读一遍（对方可能自己撤了）。
 */
async function answerSwap(card, agree) {
  if (swapBusy.value) return
  swapBusy.value = true
  requestsError.value = ''
  let failure = ''
  try {
    await staffRequest(`/api/scheduling/me/swaps/${card.id}/${agree ? 'accept' : 'reject'}`, {
      method: 'POST',
    })
    note.value = agree ? '你同意了，接下来等管理员批' : '你拒绝了，这件事到此为止'
  } catch (err) {
    if (err.status === 401) {
      leaveForStaffLogin()
      return
    }
    failure = err.message || '没回成'
  } finally {
    swapBusy.value = false
    // 回没回成都要重读一次（对方可能自己撤了）；「没回成」那句话留到重读之后再说，
    // 理由同 `cancelLeave`：重读成功会把 `requestsError` 清空。
    await loadRequests(true)
    if (failure) requestsError.value = failure
  }
}

/** 撤回确认框点了「确认」：这才真发那条 DELETE。 */
async function confirmCancel() {
  const target = cancelTarget.value
  cancelTarget.value = null
  if (target) await cancelLeave(target)
}

/** 「拒绝」确认框点了「确认」：这才真发。同意那条不走这儿（见 `answerTarget` 的注释）。 */
async function confirmAnswer() {
  const target = answerTarget.value
  answerTarget.value = null
  if (target) await answerSwap(target.card, target.agree)
}

/** 读自己那份卫生资料（`/api/hygiene/staff/me`）。
 *
 *  这一页要的三样：自己的资料（姓名 / 手机号 / 职位 / 当天的区与班次 / `admin_caps`）、
 *  专项钟点、日常钟点（"完整资料"里那一行）。三条都在**同一个响应**里，所以只发一条请求。
 *
 *  读不出来就不动上一次的资料：员工来这一页是看账号与申请，资料空着比在顶上顶一句
 *  红字好（原来那句报错是挂在卫生卡上的，卡搬走了就不在这儿报）。
 */
async function loadHygiene() {
  try {
    const me = await staffRequest('/api/hygiene/staff/me')
    staffMe.value = me.employee || {}
    deepClock.value = me.deep_clock || null
    dailyClocks.value = me.daily_clocks || null
  } catch (err) {
    if (err.status === 401) leaveForStaffLogin()
  }
}

// 成绩只报**次数**，不算百分率（t59 对照原型 05 收敛）：原型是「N 一次通过 / N 被驳回 / N 实拍」
// 三条计数 + 一句「次数口径，与红黑榜同一份记录」—— 与红黑榜看的是同一份记录、同一个口径。
// 百分率离反模式 5（把员工表现做成评分）只差一步：同一个数字换个显示方式就会被读成"我被扣了几分"。

/** 读自己的成绩（近 7 天）。跟卫生那块一样**自己一个 try**：读不出来只把这卡变成一句
 *  「读不出来 + 重试」，上面那几张卡照常显示。 */
async function loadScore(quiet = false) {
  if (!quiet) score.value = { ...score.value, state: 'loading', error: '' }
  try {
    const data = await staffRequest(`/api/hygiene/staff/me/stats?days=${SCORE_DAYS}`)
    score.value = {
      state: 'ready',
      error: '',
      passRate: data.pass_rate === null || data.pass_rate === undefined
        ? null
        : Number(data.pass_rate),
      firstPass: Number(data.first_pass) || 0,
      rejected: Number(data.rejected) || 0,
      captured: Number(data.captured) || 0,
      reasons: Array.isArray(data.reasons) ? data.reasons : [],
      // 窗口用响应里那个 `days`：服务端有 84 天保留期这一道夹子，拿它的数显示才不会跟
      // 真实窗口对不上（文案里写死「7 天」，服务端一改口径这张卡就开始撒谎）。
      days: Number(data.days) || SCORE_DAYS,
    }
  } catch (err) {
    if (err.status === 401) {
      leaveForStaffLogin()
      return
    }
    score.value = { ...score.value, state: 'error', error: err.message || '成绩读不出来' }
  }
}

/** 读「我的培训」那张窄卡（`/api/training/home`）。
 *
 *  自己一个 try：读不出来只让这张卡退成一句「这次没读出来」，不把整页打回错误态 ——
 *  这一页的主件是待回应与成绩，培训进度是顺手看一眼的东西。
 *  管理端身份打开员工页时服务端回 403，`hidden` 掉整张卡。
 */
async function loadLearning() {
  try {
    const data = await staffRequest('/api/training/home')
    const stats = data?.stats || {}
    learning.value = {
      state: 'ready',
      active: Number(stats.active) || 0,
      completed: Number(stats.completed) || 0,
      overdue: Number(stats.overdue) || 0,
      minutes: Number(stats.minutes) || 0,
      items: Array.isArray(data?.items) ? data.items : [],
    }
  } catch (err) {
    if (err.status === 401) {
      leaveForStaffLogin()
      return
    }
    if (err.status === 403) {
      learning.value = { ...learning.value, state: 'hidden' }
      return
    }
    learning.value = { ...learning.value, state: 'error' }
  }
}

// 「我的」那一块（2026-10-05 用户裁定）——**从卫生页整块搬来**。
//
// 原来它在 `/workbench/staff/clean` 是第五格 tab「我」，与待办 / 专项 / 整改 / 榜四条平级：
// 一条 tab 条上混了三种性质（任务 / 信息 / 设置）。账号设置属于「我的」这一页
// （底栏那一格指的就是 `/workbench/staff/today`），所以连人带逻辑搬到这一页尾部：
// 三行入口（修改个人信息 / 修改密码 / 重新选择区域和班次）+ 一条自己的资料。
// 逻辑是照搬的（手机号正则、改号前那次确认、两条 PATCH、成功与失败的提示语），
// 只换了容器写法：这一页的表单走 `.form-row` / `.input` / `.modal-*`（与请假、换班
// 同一个底子），不再借用卫生页那套 `.staff-field` / `.staff-input`（那套样式的作用域
// 是 `.hygiene-work`，在「今天」页上落不下来）。
const profileOpen = ref(false)
const profileName = ref('')
const profilePhone = ref('')
const profileSaving = ref(false)
const profileError = ref('')
const profileFlash = ref('')
const profilePhoneConfirmOpen = ref(false)
const passwordOpen = ref(false)
// t71：资料表折叠后的二级视图（页内弹层，不开新路由）
const moreOpen = ref(false)
// 资料卡折叠状态：`<details>` 自己管开合，这里只跟着换右上角「展开 / 收起」。
const meOpen = ref(false)
const currentPassword = ref('')
const newPassword = ref('')
const confirmPassword = ref('')
const passwordSaving = ref(false)
const passwordError = ref('')
const passwordFlash = ref('')

// 专项截止（原来也在「我」那张资料里）：钟点随 `/api/hygiene/staff/me` 下来，跟日常那个
// `hygieneDue` 一个来源，所以这一页不再另发请求。
const deepDue = computed(() => (deepClock.value && deepClock.value.hhmm) || '')

function openProfile() {
  passwordOpen.value = false
  profileError.value = ''
  profileFlash.value = ''
  profileName.value = (staffMe.value && staffMe.value.name) || ''
  profilePhone.value = (staffMe.value && staffMe.value.phone) || ''
  profileOpen.value = true
}

function closeProfile() {
  profileOpen.value = false
  profileError.value = ''
}

const PHONE_PATTERN = /^1[3-9]\d{9}$/

/** 手机号是登录账号，改错一位 = 下次登不进来。改号必须先确认。 */
function phoneChanged() {
  const current = String((staffMe.value && staffMe.value.phone) || '')
  return profilePhone.value.trim() !== current
}

async function saveProfile() {
  if (profileSaving.value || !staffMe.value) return
  const nextPhone = profilePhone.value.trim()
  if (!PHONE_PATTERN.test(nextPhone)) {
    profileError.value = '手机号格式不对，应该是 11 位、以 1 开头的号码。'
    return
  }
  // 姓名随便改，手机号不行：它是登录账号，且 30 天内只能靠管理员救回来。
  if (phoneChanged() && !profilePhoneConfirmOpen.value) {
    profilePhoneConfirmOpen.value = true
    return
  }
  profilePhoneConfirmOpen.value = false
  profileSaving.value = true
  profileError.value = ''
  profileFlash.value = ''
  try {
    const data = await staffRequest('/api/hygiene/staff/me', {
      method: 'PATCH',
      body: {
        name: profileName.value.trim(),
        phone: nextPhone,
      },
    })
    staffMe.value = { ...staffMe.value, ...(data.employee || {}) }
    profileOpen.value = false
    profileFlash.value = '个人信息已保存，手机号下次登录生效。'
  } catch (err) {
    // 401 回员工登录：与这一页其它几条请求同一个走法（原卫生页那两处没写这一段，
    // 搬过来时补齐 —— 会话过期时不该只把话咽成一句「保存失败」）。
    if (err.status === 401) {
      leaveForStaffLogin()
      return
    }
    profileError.value = err.message || '保存个人信息失败'
  } finally {
    profileSaving.value = false
  }
}

function openPassword() {
  profileOpen.value = false
  passwordError.value = ''
  passwordFlash.value = ''
  currentPassword.value = ''
  newPassword.value = ''
  confirmPassword.value = ''
  passwordOpen.value = true
}

function closePassword() {
  passwordOpen.value = false
  passwordError.value = ''
  currentPassword.value = ''
  newPassword.value = ''
  confirmPassword.value = ''
}

async function savePassword() {
  if (passwordSaving.value) return
  passwordError.value = ''
  passwordFlash.value = ''
  if (newPassword.value !== confirmPassword.value) {
    passwordError.value = '两次输入的新密码不一致'
    return
  }
  passwordSaving.value = true
  try {
    await staffRequest('/api/hygiene/staff/password', {
      method: 'PATCH',
      body: {
        current_password: currentPassword.value,
        new_password: newPassword.value,
        confirm_password: confirmPassword.value,
      },
    })
    passwordOpen.value = false
    currentPassword.value = ''
    newPassword.value = ''
    confirmPassword.value = ''
    passwordFlash.value = '密码已修改，其他设备上的登录已失效。'
  } catch (err) {
    if (err.status === 401) {
      leaveForStaffLogin()
      return
    }
    passwordError.value = err.message || '修改密码失败'
  } finally {
    passwordSaving.value = false
  }
}

/** 第三行「重新选择区域和班次」：票 10 起员工**不能**自选班次和工作区 —— 今天在哪由
 *  排班决定。这一页改成「我的」之后，最能回答「我哪天在哪个区」的是整月，所以点一下
 *  送到整月（那一天点开就是名单与工作区）。不摆一个改不动的选择器：那正是票 10 撤掉的东西。 */
function openShiftNotice() {
  router.push('/workbench/staff/month')
}


/**
 * 弹层的焦点陷阱与背景隔离（t68 / ③-3h）：**一套实现覆盖全部五个手写弹层**。
 *
 * 为什么不逐个弹层写：五个 `.modal-overlay` 是同一文件里的兄弟块，逐个埋监听会漂。
 * 这里只认「有没有弹层开着」——
 *  - 开着 → 背景 `inert`（底层对辅助技术不可达、Tab 也进不去）、焦点送进弹层、
 *            Tab / Shift+Tab 在弹层内循环，不落到后面的页面上；
 *  - 关掉 → 焦点回到打开它的那颗按钮（否则焦点掉到 body，键盘用户直接迷路）。
 * 写法照 `views/hygiene/HygieneHomeView.vue` 里那套（全仓此前唯一在用 `inert` 的地方）。
 */
const anyModalOpen = computed(() => [profileOpen, passwordOpen, moreOpen, healthCertOpen].some((r) => Boolean(r.value)))
const FOCUSABLE = 'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])'
let lastFocusedElement = null

function focusablesIn(box) {
  if (!box) return []
  return [...box.querySelectorAll(FOCUSABLE)]
}

function onModalKeydown(event) {
  if (event.key !== 'Tab' || !anyModalOpen.value) return
  const box = document.querySelector('.modal-overlay .modal-box')
  const list = focusablesIn(box)
  if (!box || !list.length) return
  const first = list[0]
  const last = list[list.length - 1]
  const inside = box.contains(document.activeElement)
  if (event.shiftKey && (document.activeElement === first || !inside)) {
    event.preventDefault(); last.focus()
  } else if (!event.shiftKey && (document.activeElement === last || !inside)) {
    event.preventDefault(); first.focus()
  }
}

watch(anyModalOpen, async (open) => {
  if (open) {
    lastFocusedElement = document.activeElement
    await nextTick()
    const box = document.querySelector('.modal-overlay .modal-box')
    const list = focusablesIn(box)
    if (list.length) list[0].focus()
    else if (box) { box.setAttribute('tabindex', '-1'); box.focus() }
  } else if (lastFocusedElement && lastFocusedElement.focus) {
    lastFocusedElement.focus()
    lastFocusedElement = null
  }
})

onMounted(() => {
  document.addEventListener('keydown', onModalKeydown)
  // 名字与页面清单（`router/pageRoutes.json` 里 `/workbench/staff/today` 那一行）同一个：
  // 这一页从「今天 + 我的」两件事收窄成「我的」——「今天」那一格归工作台首页，底栏这一格是账号与
  // 自己的申请/成绩/权限。两页的浏览器标签不再共用同一个词。
  document.title = workbenchDocumentTitle('我的')
  // 从首页「请假 / 换班」直达过来的（`?act=&date=`）：转进月历那一天，不在这一页再挂表单。
  if (forwardDayAction()) return
  // 顺手读一次自己的申请：有等着批的、或别人问我换班的，一进「我的」就能看见（读不出来不吭声）。
  loadRequests(true)
  // 自己那份卫生资料（「我的」那一块）也自己拉，跟排班卡并行、失败不影响它。
  loadHygiene()
  // 「我的成绩」也自己拉：它读的是另一条接口（`/staff/me/stats`），弱网下不用排在
  // 资料那一跳后面。
  loadScore()
  // 学习进度同理，第三条接口（`/api/teaching/me/overview`）；读不出来只是那张卡不显示数字。
  loadLearning()
})

onUnmounted(() => document.removeEventListener('keydown', onModalKeydown))

/**
 * **测试专用暴露面（t72）**：`openModal('more' | 'profile' | 'password' | 'healthcert')`。
 * 为什么要开这个口子：弹层的入口按钮依赖数据（无班次 / 资料没读到时按钮不可点，
 * 健康证横条本身也是条件渲染的），而焦点陷阱与背景隔离的判据必须在**弹层开着**的
 * 前提下实测 —— 见 `__tests__/todayModalFocus.test.js`。生产代码不会调用它。
 */
function openModal(key) {
  const map = {
    more: moreOpen, profile: profileOpen, password: passwordOpen, healthcert: healthCertOpen,
  }
  const target = map[key]
  if (!target) throw new Error('unknown modal: ' + key)
  target.value = true
}
defineExpose({ openModal })

// 实时（nudge + pull）：店长改了我的班、批了我的假、有人找我换班、或者我这区的卫生
// 变了 —— 三块各拉各的（都是轻量 GET，nudge 本身不带数据），一次全刷到。
// 换班那条尤其要紧：对方不开页面就永远不知道有人找他换。
// 成绩那一块也在这儿重读：验收（通过 / 驳回）是店长在别处做的动作，nudge 是那张卡
// 唯一能自己变新的机会 —— 不挂在这条上，员工得等下次开页面才看得到新数字。
// 今天的活那一块归工作台首页，它有自己的订阅；这一页只重读自己这三份数据。
useNudgePull({
  id: 'today-page',
  topics: ['scheduling', 'hygiene'],
  pull: () => {
    loadRequests(true)
    loadHygiene()
    loadScore(true)
  },
})
</script>

<template>
  <div class="today-page hygiene-staff">
    <!-- 页头（B 案 v3 · IA 第二层）：这一页是「我的」，不再承担「今天」。
         右手两个入口：整月（班/区与那一天的操作单）、加班与补钟（员工自己的加班台账，
         手机端 1 击可达；这一页只有 staff 会话能进，所以不用再判身份）。 -->
    <header class="tTop" :inert="anyModalOpen || null">
      <div class="tTop-main">
        <!-- 页头只有这一行标题（2026-11-20）：原来上面还压着一条眉标「我的」，与 H1
             逐字重复，手机上一屏里同一句话写两遍、还把 H1 往下顶。眉标整条删掉 ——
             这一页不需要它说明自己是谁，底栏那一格与路由标题都已经在说。 -->
        <h1 class="tDay">我的</h1>
      </div>
      <div class="tTop-side">
        <router-link class="tTop-link" to="/workbench/staff/month">整月 ›</router-link>
        <router-link class="tTop-link" to="/workbench/staff/overtime">加班与补钟 ›</router-link>
      </div>
      <!-- 退出**不在这里**（D5）：工作台外壳顶栏已经有一颗（`WorkbenchLayout` 的
           `WorkbenchExitButton`，员工那一档走同一条 `useStaffLogout`）。 -->
    </header>

    <div class="tA-body" :inert="anyModalOpen || null">
      <!-- 健康证提示（横条）：它说的是「我的档案得去办」，跟着「我的」走。
           横条右手是员工自助入口（2026-11）：只能更新到期日，新证核验仍归管理员。 -->
      <div
        v-if="healthCertAlert"
        class="hy-staff-alert health-cert-alert"
        :class="healthCertTone"
      >
        <span class="health-cert-alert-text" role="status">{{ healthCertAlert }}</span>
        <button type="button" class="health-cert-action" @click="openHealthCert">更新健康证</button>
      </div>

      <!-- ① 待你回应：别人找我换班（要点头 / 拒绝）与我自己提的申请（看状态 / 撤回）。
           两块保留原样，统一归到这个小节下。 -->
      <section class="my-group">
        <h2 class="group-h">待你回应</h2>

        <!-- 动作回执（撤回了 / 回应了）：只在刚做过动作时出现。 -->
        <p v-if="note" class="tA-note">{{ note }}</p>

        <!-- 别人问我换班（票 09）：他还没等到我点头，店长那边看不见这条。 -->
        <section v-if="incoming.length" class="tA-card swap">
          <div class="tA-hd">
            <i class="led warn" aria-hidden="true"></i>
            <h2>换班</h2>
            <span class="tag swap">{{ incoming.length }} 条等我回应</span>
          </div>
          <ul class="tL-list">
            <li v-for="card in incoming" :key="card.id" class="tL-row">
              <span class="tL-line">{{ incomingLine(card) }}<template v-if="card.note"> · 事由：{{ card.note }}</template></span>
              <span class="tL-acts">
                <button
                  class="btn tL-cancel"
                  type="button"
                  :disabled="swapBusy"
                  @click="answerSwap(card, true)"
                >同意并转管理员</button>
                <button
                  class="btn tL-cancel"
                  type="button"
                  :disabled="swapBusy"
                  @click="answerTarget = { card, agree: false }"
                >拒绝</button>
              </span>
            </li>
          </ul>
        </section>

        <!-- 我自己提的申请（票 08 请假、票 09 换班）：只在提过或读出错时才占地方。 -->
        <section v-if="requests.length || requestsError" class="tA-card leave">
          <div class="tA-hd">
            <i class="led" :class="requestsError ? 'bad' : 'warn'" aria-hidden="true"></i>
            <h2>我的申请</h2>
            <span class="hint">{{ requests.length }} 条</span>
          </div>
          <p v-if="requestsError" class="tA-sub">{{ requestsError }}</p>
          <ul class="tL-list">
            <li v-for="request in requests" :key="request.id">
              <span class="tL-line">{{ requestLine(request) }}</span>
              <button
                v-if="canCancel(request)"
                class="btn tL-cancel"
                type="button"
                :disabled="leaveBusy"
                @click="cancelTarget = request"
              >撤回</button>
            </li>
          </ul>
          <p class="tA-sub">
            请假批了那天写「请假」；换班要对方先同意、管理员再批，批完两个人才对调。
          </p>
        </section>

        <!-- 进页面那次申请列表没读出来：空态横条（≤64px），不占面板头。 -->
        <section v-if="requestsUnread" class="tA-card leave empty-strip">
          <i class="led bad" aria-hidden="true"></i>
          <p class="strip-text">有没有人找你换班、申请到哪一步，这一次没读出来</p>
          <button
            class="btn strip-btn"
            type="button"
            :disabled="leaveBusy || swapBusy"
            @click="loadRequests()"
          >重试</button>
        </section>

        <!-- 一条都没有时也不留一块空白：一句横条说明「现在没事」。 -->
        <p
          v-if="!incoming.length && !requests.length && !requestsError && !requestsUnread"
          class="tA-sub empty-line"
        >现在没有等你回应的换班或申请。</p>
      </section>

      <!-- ①.5 我的培训（2026-11-29 培训系统）：窄卡，只报在学 / 已完成 / 逾期。
           放在待回应之后、成绩之前 —— 成绩是"我干得怎么样"，培训是"我还没补的课"，
           都属于"我自己"；逾期会亮红灯，但不把整张卡塞进「待你回应」（培训页里另有清单）。 -->
      <section v-if="learning.state !== 'hidden'" class="tA-card learning">
        <div class="tA-hd">
          <i class="led" aria-hidden="true"></i>
          <h2>我的培训</h2>
          <span class="hint">累计 {{ formatMinutes(learning.minutes) }}</span>
        </div>

        <p v-if="learning.state === 'loading'" class="tA-sub">正在读…</p>

        <template v-else-if="learning.state === 'error'">
          <p class="tA-sub">这次没读出来。</p>
          <div class="acts">
            <button class="btn" type="button" @click="loadLearning()">重试</button>
          </div>
        </template>

        <template v-else>
          <dl class="score-split">
            <div>
              <dt>在学</dt>
              <dd>{{ learning.active }} 门</dd>
            </div>
            <div>
              <dt>已完成</dt>
              <dd>{{ learning.completed }} 门</dd>
            </div>
            <div>
              <dt>逾期</dt>
              <dd>{{ learning.overdue }} 门</dd>
            </div>
          </dl>

          <ul v-if="learning.items.length" class="tL-list">
            <li v-for="row in learning.items.slice(0, 2)" :key="row.enrollment_id">
              <span class="tL-line">
                {{ row.title }}
                <span class="tL-hint">{{ row.overdue ? '已逾期' : row.status === 'completed' ? '已完成' : row.completed_chapters + '/' + row.total_chapters + ' 章' }}</span>
              </span>
            </li>
          </ul>

          <div class="acts">
            <router-link class="btn" :to="TRAINING_STAFF_HOME_PATH">看我的培训 ›</router-link>
          </div>
        </template>
      </section>

      <!-- ② 成绩（2026-10-05 用户裁定）：近 7 天的次数 + 被驳回的原因分布。
           百分率在 t59 按原型 05 收敛掉了：只报次数。 -->
      <section class="tA-card score">
        <div class="tA-hd">
          <i class="led" :class="scoreLed" aria-hidden="true"></i>
          <h2>成绩</h2>
          <span class="hint">近 {{ score.days }} 天</span>
        </div>

        <p v-if="score.state === 'loading'" class="tA-sub">正在读你的成绩…</p>

        <template v-else-if="score.state === 'error'">
          <p class="tA-sub">{{ score.error }}</p>
          <div class="acts">
            <button class="btn" type="button" @click="loadScore()">重试</button>
          </div>
        </template>

        <!-- 还没开始（`pass_rate === null`）：这一格**不给任何数字**，包括 0%。
             0 是"交了但都被驳"，"还没交过"是另一件事 —— 给新人看 0%，他会当成
             已经被扣了一分，而这张卡存在的理由正好相反：让他愿意交第一项。 -->
        <template v-else-if="score.passRate === null">
          <p class="score-empty">近 {{ score.days }} 天还没交过活，交一项就有记录 —— 现在不算你落后。</p>
          <!-- 空态不能只说「交一项」却不给入口：员工看完这句就得自己找卫生页。
               目标页是员工自己的卫生任务（那里有今天要交的项），不是管理端。 -->
          <div class="acts">
            <router-link class="btn" to="/workbench/staff/clean">去卫生交一项 ›</router-link>
          </div>
        </template>

        <template v-else>
          <dl class="score-split">
            <div>
              <dt>一次通过</dt>
              <dd>{{ score.firstPass }} 项</dd>
            </div>
            <div>
              <dt>被驳回</dt>
              <dd>{{ score.rejected }} 次</dd>
            </div>
            <div>
              <dt>实拍</dt>
              <dd>{{ score.captured }} 项</dd>
            </div>
          </dl>
        </template>

        <!-- 口径收进卡内折叠：数字的解释跟着数字走，但不占常驻行数。
             summary 原生的展开标记被样式隐藏了，这里自己带一颗箭头：只写「口径」
             两个字，真机上看着像内容缺失（走查截图）。 -->
        <details class="card-rules">
          <summary>成绩口径<span class="card-rules-arrow" aria-hidden="true">▸</span></summary>
          <p class="tA-sub">次数口径，与红黑榜同一份记录。</p>
        </details>

        <!-- 驳回原因比数字更有用：员工要知道的是"我老在哪件事上栽"。一行一条、带次数
             （服务端已按次数排好、最多 5 条）。一条原因都没有时整块不出现。 -->
        <div v-if="score.reasons.length" class="score-reasons">
          <p class="score-reasons-hd">被驳回的地方</p>
          <ul>
            <li v-for="item in score.reasons" :key="item.reason">
              <span>{{ item.reason }}</span>
              <em>{{ item.count }} 次</em>
            </li>
          </ul>
        </div>
      </section>

      <!-- ③ 我的资料（账号设置）：收起成一行入口，点开才是资料与三行设置。
           收起的 details 里那几颗按钮仍是真按钮（测试与键盘都照常可达）。 -->
      <details class="tA-card me" @toggle="meOpen = $event.target.open">
        <summary class="me-sum">
          <i class="led sig" aria-hidden="true"></i>
          <span class="me-sum-title">我的资料</span>
          <span v-if="staffMe" class="me-sum-name">{{ staffMe.name || staffMe.phone }}</span>
          <span class="me-sum-more">{{ meOpen ? '收起 ›' : '展开 ›' }}</span>
        </summary>
        <div class="me-body">
          <p v-if="profileFlash" class="me-flash" role="status">{{ profileFlash }}</p>
          <p v-if="passwordFlash" class="me-flash" role="status">{{ passwordFlash }}</p>
          <dl v-if="staffMe" class="me-meta">            <div>
              <dt>手机号</dt>
              <dd>{{ staffMe.phone }}</dd>
            </div>
            <div>
              <dt>当天区域</dt>
              <dd>{{ staffMe.zone_name || '未选' }}</dd>
            </div>
            <div>
              <dt>当天班次</dt>
              <dd>{{ hygieneShiftLabel(staffMe.shift) }}</dd>
            </div>            <!-- 档案两行（2026-10 花名册改版）：入职日期与健康证到期日由超管在花名册里补录，
                 员工自己只读。底薪与身份证号**不下发也不显示**（敏感字段边界）。 -->
            <div>
              <dt>入职日期</dt>
              <dd>{{ staffMe.hire_date || '未设置' }}</dd>
            </div>
            <div>
              <dt>健康证到期日</dt>
              <!-- 没办证的人（2026-10-13 起注册页允许「暂时没有健康证」）写「未办理」：
                   这一栏本来就叫"到期日"，空着写「未设置」看不出是没证还是没填。 -->
              <dd>{{ staffMe.health_cert_expires_on || '未办理' }}</dd>
            </div>
            <!-- 工龄奖（票 05）：档位与下次调整月都是**自己那份**信息（入职日期本来就
                 在这儿显示），所以这一行不碰敏感字段边界。入职日期没补时不渲染它 ——
                 算不出来就不摆一个「未调整」在那儿让人误会。 -->
            <div v-if="staffMe.hire_date">
              <dt>工龄奖</dt>
              <dd>
                {{ seniorityText }}
                <template v-if="seniorityNextText"> · {{ seniorityNextText }}</template>
              </dd>
            </div>
          </dl>
          <!-- 折走的 5 项（姓名/本班日常截止/专项截止/职位/生日）：不在本屏铺开，但必须可达（t71） -->
          <div class="me-more">
            <button class="btn tL-cancel" type="button" @click="moreOpen = true">完整资料 ›</button>
          </div>
          <ul class="tL-list">
            <li>
              <span class="tL-line">修改个人信息</span>
              <!-- 资料（`staffMe`）没读出来时这两行点不动：表单要拿姓名与手机号做初值，
                   点开了也只会是空的（原来「我」那一格整块挂在 `v-if="employee"` 上，
                   同一个保证）。第三行不依赖它。 -->
              <button class="btn tL-cancel" type="button" :disabled="!staffMe" @click="openProfile">修改</button>
            </li>
            <li>
              <span class="tL-line">修改密码</span>
              <button class="btn tL-cancel" type="button" :disabled="!staffMe" @click="openPassword">修改</button>
            </li>
            <li>
              <span class="tL-line">重新选择区域和班次</span>
              <!-- 按钮上不写「修改」：票 10 起员工改不了它，点一下是去看为什么 + 该找谁
                   （送到整月：那一天点开就是名单与工作区）。 -->
              <button class="btn tL-cancel" type="button" @click="openShiftNotice">怎么改</button>
            </li>
          </ul>
          <p class="tA-sub">专项全店可用；整改按你的工作区显示。所有现场照片都需实拍。</p>
        </div>
      </details>

      <!-- 规则说明（常驻说明收进折叠入口，一屏不被长句占满）。 -->
      <details class="tA-foot rules">
        <summary>规则说明 ›</summary>
        <p class="tA-sub sched-note">今天上哪个班、在哪个区由排班决定；本月的班看「整月」。请假、换班在月历上点那一天办（排班页由管理员管理）。</p>
        <p class="tA-sub">点「同意并转管理员」才会轮到管理员批；不点，这件事就停在你这里。</p>
        <p class="tA-sub">排班只说班次，不说几点上班 —— 钟点只有卫生那边才有（逾期点）。</p>
      </details>

      <!-- ④ 你能做的事（票 01 / ADR 0093）：放在最后。分组 + 默认只展开前 2 项；
           整行可点（≥64px），行内只留 chevron，说明限一行省略。 -->
      <section v-if="staffCapCount" class="tA-card caps">
        <div class="tA-hd">
          <i class="led sig" aria-hidden="true"></i>
          <h2>你能做的事</h2>
          <!-- 档位那颗胶囊：原来在账号信息里的「卫生权限」那一行，票 01 起搬到这里 ——
               同一件事只说一遍。措辞 2026-10-14 从「现场复核」改成「管理权限」：花名册上
               可勾的现在有十项，其中人事管理 / 损耗分析 / 备货复盘 / 岗位二维码 / 厨房采购 / 菜品状态
               不是「复核」，写着那个词就成假话。 -->
          <span class="hint">管理权限 · {{ staffCapCount }} 项</span>
        </div>

        <p class="cap-group">今天会用到</p>
        <ul class="cap-list">
          <li
            v-for="(item, idx) in capsToday"
            :key="item.key"
            class="cap-row"
            :class="{ off: !item.granted }"
            v-show="capsExpanded || idx < 2"
          >
            <span class="cap-mark" aria-hidden="true">{{ item.granted ? '✓' : '—' }}</span>
            <span class="cap-name">{{ item.label }}</span>
            <span class="cap-note">{{ item.granted ? item.note : '超级管理员还没开给你' }}</span>
            <span class="cap-chev" aria-hidden="true">›</span>
            <!-- 整行可点：按钮是 44×44 的透明覆盖层（键盘与读屏仍是一颗真按钮）。 -->
            <button
              v-if="item.granted"
              class="cap-go"
              type="button"
              :data-to="CAP_ROUTES[item.key]"
              :aria-label="`去${item.label}`"
              @click="router.push(CAP_ROUTES[item.key])"
            />
          </li>
        </ul>

        <template v-if="capsOther.length">
          <p class="cap-group" v-show="capsExpanded">其他</p>
          <ul class="cap-list" v-show="capsExpanded">
            <li
              v-for="item in capsOther"
              :key="item.key"
              class="cap-row"
              :class="{ off: !item.granted }"
            >
              <span class="cap-mark" aria-hidden="true">{{ item.granted ? '✓' : '—' }}</span>
              <span class="cap-name">{{ item.label }}</span>
              <span class="cap-note">{{ item.granted ? item.note : '超级管理员还没开给你' }}</span>
              <span class="cap-chev" aria-hidden="true">›</span>
              <button
                v-if="item.granted"
                class="cap-go"
                type="button"
                :data-to="CAP_ROUTES[item.key]"
                :aria-label="`去${item.label}`"
                @click="router.push(CAP_ROUTES[item.key])"
              />
            </li>
          </ul>
        </template>

        <button
          v-if="staffCaps.length > 2"
          class="cap-more"
          type="button"
          :aria-expanded="capsExpanded ? 'true' : 'false'"
          @click="capsExpanded = !capsExpanded"
        >{{ capsExpanded ? '收起' : `展开其余 ${staffCaps.length - 2} 项` }}</button>
      </section>
    </div>

    <!-- 「完整资料」二级视图（t71 / ③-3k）：本屏按裁定只列 6 行，其余 5 项在这里。
         刻意做成**页内弹层**而不是新路由（路由路径一个字节不改），复用
         `.modal-overlay/.modal-box` → 自动继承 t68 的焦点陷阱 + 背景 inert。 -->
    <div
      v-if="moreOpen"
      class="modal-overlay"
      role="dialog"
      aria-modal="true"
      aria-labelledby="me-more-title"
      @click.self="moreOpen = false"
    >
      <div class="modal-box">
        <div class="modal-header">
          <h3 id="me-more-title">完整资料</h3>
          <button class="btn" type="button" @click="moreOpen = false">关闭</button>
        </div>
        <dl v-if="staffMe" class="me-meta">
          <div>
            <dt>姓名</dt>
            <dd>{{ staffMe.name || '未设置' }}</dd>
          </div>
          <div v-if="hygieneDue">
            <dt>本班日常截止</dt>
            <dd>{{ hygieneDue }} 前交</dd>
          </div>
          <div v-if="deepDue">
            <dt>专项截止</dt>
            <dd>{{ deepDue }} 前做完</dd>
          </div>
          <div>
            <dt>职位</dt>
            <dd>{{ employeeTitle(staffMe) || '未设置' }}</dd>
          </div>
          <div v-if="staffMe.birthday">
            <dt>生日</dt>
            <dd>{{ birthdayText(staffMe.birthday) }}</dd>
          </div>
        </dl>
      </div>
    </div>

    <!-- 修改个人信息（从卫生页的「我」搬来）：姓名随便改，手机号是登录账号 ——
         改号那一次要先过确认框（这一块最下面那个）。 -->
    <div
      v-if="profileOpen"
      class="modal-overlay"
      role="dialog"
      aria-modal="true"
      aria-labelledby="profile-sheet-title"
      @click.self="closeProfile"
    >
      <div class="modal-box">
        <div class="modal-header">
          <h3 id="profile-sheet-title">修改个人信息</h3>
          <button class="btn" type="button" @click="closeProfile">关闭</button>
        </div>
        <div class="form-row">
          <label for="profile-name">姓名</label>
          <input
            id="profile-name"
            v-model="profileName"
            class="input"
            type="text"
            maxlength="40"
            autocomplete="name"
          >
        </div>
        <div class="form-row">
          <label for="profile-phone">手机号</label>
          <input
            id="profile-phone"
            v-model="profilePhone"
            class="input"
            type="tel"
            inputmode="numeric"
            maxlength="11"
            pattern="1[3-9]\d{9}"
            autocomplete="username"
          >
        </div>
        <p class="tA-sub">手机号也是登录账号；保存后请用新手机号登录。改号前会再确认一次。</p>
        <p v-if="profileError" class="tL-err" role="alert">{{ profileError }}</p>
        <div class="modal-footer">
          <button class="btn" type="button" :disabled="profileSaving" @click="closeProfile">取消</button>
          <button
            class="btn btn-primary"
            type="button"
            :disabled="profileSaving"
            @click="saveProfile"
          >{{ profileSaving ? '正在保存…' : '保存' }}</button>
        </div>
      </div>
    </div>

    <!-- 修改密码（同上，从卫生页的「我」搬来）：校验在客户端先做一遍（两次输入一致），
         真正的规则仍在服务端。 -->
    <div
      v-if="passwordOpen"
      class="modal-overlay"
      role="dialog"
      aria-modal="true"
      aria-labelledby="password-sheet-title"
      @click.self="closePassword"
    >
      <div class="modal-box">
        <div class="modal-header">
          <h3 id="password-sheet-title">修改密码</h3>
          <button class="btn" type="button" @click="closePassword">关闭</button>
        </div>
        <div class="form-row">
          <label for="password-current">当前密码</label>
          <input
            id="password-current"
            v-model="currentPassword"
            class="input"
            type="password"
            autocomplete="current-password"
          >
        </div>
        <div class="form-row">
          <label for="password-new">新密码</label>
          <input
            id="password-new"
            v-model="newPassword"
            class="input"
            type="password"
            minlength="8"
            autocomplete="new-password"
          >
        </div>
        <div class="form-row">
          <label for="password-confirm">确认新密码</label>
          <input
            id="password-confirm"
            v-model="confirmPassword"
            class="input"
            type="password"
            minlength="8"
            autocomplete="new-password"
          >
        </div>
        <p class="tA-sub">修改后保留当前设备登录，其他设备上的登录会失效。</p>
        <p v-if="passwordError" class="tL-err" role="alert">{{ passwordError }}</p>
        <div class="modal-footer">
          <button class="btn" type="button" :disabled="passwordSaving" @click="closePassword">取消</button>
          <button
            class="btn btn-primary"
            type="button"
            :disabled="passwordSaving"
            @click="savePassword"
          >{{ passwordSaving ? '正在保存…' : '修改密码' }}</button>
        </div>
      </div>
    </div>

    <!-- 更新健康证（2026-11，工作台未落地项）：横条上的入口落到这里。
         员工只填**新证到期日**，办理日期由服务端反推落库（花名册读的就是那一列）；
         没有核验流 —— 保存后管理员在花名册看到新日期，但没人核对实体证。 -->
    <div
      v-if="healthCertOpen"
      class="modal-overlay"
      role="dialog"
      aria-modal="true"
      aria-labelledby="health-cert-title"
      @click.self="closeHealthCert"
    >
      <div class="modal-box">
        <div class="modal-header">
          <h3 id="health-cert-title">更新健康证</h3>
          <button class="btn" type="button" @click="closeHealthCert">关闭</button>
        </div>
        <div class="form-row">
          <label for="health-cert-expires">新的到期日</label>
          <LuyunDatePicker
            v-model="healthCertExpires"
            input-id="health-cert-expires"
            :min-date="todayInChina()"
            placeholder="选择到期日"
            aria-label="新的健康证到期日"
          />
        </div>
        <div class="form-row">
          <label for="health-cert-note">说明（选填）</label>
          <input
            id="health-cert-note"
            v-model="healthCertNote"
            class="input"
            type="text"
            maxlength="100"
            placeholder="例如：新证已办，原件在店里"
          >
        </div>
        <p class="tA-sub">
          当前有效期至 {{ (staffMe && staffMe.health_cert_expires_on) || '未办理' }}。
          保存后管理员在花名册能看到新日期；到期日当天仍有效，次日起算过期。
        </p>
        <p v-if="healthCertError" class="tL-err" role="alert">{{ healthCertError }}</p>
        <div class="modal-footer">
          <button class="btn" type="button" :disabled="healthCertSaving" @click="closeHealthCert">取消</button>
          <button
            class="btn btn-primary"
            type="button"
            :disabled="healthCertSaving"
            @click="saveHealthCert"
          >{{ healthCertSaving ? '正在保存…' : '保存' }}</button>
        </div>
      </div>
    </div>

    <!-- 撤回 / 拒绝先过确认框（不可逆，手机上一误触没有回头路）。同意不弹：
         后面还有店长那道闸，跟店长端「批准不弹、驳回弹」同一个口径。 -->
    <ConfirmDialog
      v-if="cancelTarget"
      title="撤回这条申请"
      message="撤回后这条申请就结束了，要重新提一次。排班一个字不改。"
      confirm-label="撤回"
      danger
      @confirm="confirmCancel"
      @cancel="cancelTarget = null"
    />
    <ConfirmDialog
      v-if="answerTarget"
      title="拒绝这次换班"
      message="拒绝之后这件事就结束了，对方会看到你拒绝了；你的班照旧。"
      confirm-label="拒绝"
      danger
      @confirm="confirmAnswer"
      @cancel="answerTarget = null"
    />

    <!-- 改手机号要先确认（跟卫生页那颗一样）：手机号是登录账号，打错一位下次就登不进来。
         文案里的号码取的是输入框里那个待保存的值。 -->
    <ConfirmDialog
      v-if="profilePhoneConfirmOpen"
      title="确认改手机号"
      :message="`手机号是登录账号。改成 ${profilePhone.trim()} 之后，下次登录要用新号；打错一位就得找管理员改回来。`"
      confirm-label="确认改号"
      danger
      @confirm="saveProfile"
      @cancel="profilePhoneConfirmOpen = false"
    />
  </div>
</template>

<style scoped>
/* B 案 v3 · 信息架构重排第二层（2026-10-19）：这一页是「我的」，不再承担「今天」。
   页头（kicker + H1 + 右手「整月 ›」）→ 待你回应 → 成绩 → 我的资料 → 你能做的事。
   元素语言仍只有三种：面板、列表行、读数；全部走语义令牌，不写裸色值。 */
.today-page {
  min-height: 100vh;
  background: var(--surface-0);
  color: var(--ink);
  font-family: var(--font-sans);
  padding-bottom: calc(80px + var(--safe-b));
}

/* ── 页头 ──────────────────────────────────────────────────────────────── */
.tTop {
  display: flex;
  align-items: flex-end;
  justify-content: space-between;
  gap: 12px;
  padding: max(16px, var(--safe-t)) max(16px, var(--safe-r)) 12px max(16px, var(--safe-l));
}

.tTop-main { min-width: 0; }

.tDay {
  margin: 0;
  font: 600 26px/1 var(--font-sans);
  letter-spacing: .01em;
  color: var(--ink);
}

.tTop-side {
  display: flex;
  align-items: center;
  justify-content: flex-end;
  gap: 8px;
  flex: none;
}

/* 页头右手的两个入口：整月、加班与补钟。≥48px 方角、描边式（与页内次按钮同一套）。
   nowrap：320 宽的机器上两串中文要是折行，页头会被顶高。 */
.tTop-link {
  display: inline-flex;
  align-items: center;
  min-height: 48px;
  padding: 0 12px;
  font-size: 11.5px;
  color: var(--ink);
  background: var(--surface-1);
  box-shadow: 2px 2px 0 var(--shadow-ink);
  text-decoration: none;
  white-space: nowrap;
  border: var(--edge-w, 2px) solid var(--edge);
  border-radius: var(--r-1);
}
.tTop-link:hover {
  border-color: var(--action);
  color: var(--action);
}

/* ── 状态 LED（全页统一 6px）─────────────────────────────────────────── */
.led {
  width: 6px;
  height: 6px;
  flex: none;
  display: inline-block;
  border-radius: 50%;
  background: var(--ink-faint);
}
.led.ok { background: var(--ok); }
.led.warn { background: var(--warn); }
.led.bad { background: var(--danger); }
.led.sig { background: var(--action); }
.led.idle { background: var(--ink-faint); }

/* ── 页面主体 ────────────────────────────────────────────────────────── */
.tA-body {
  padding: 0 16px 26px;
  display: flex;
  flex-direction: column;
  gap: 14px;
}

/* 小节（待你回应）：一个眉标 + 它下面那两块面板。 */
.my-group {
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.group-h {
  margin: 4px 2px 0;
  font: 500 9.5px/1 var(--font-sans);
  letter-spacing: .22em;
  color: var(--ink-faint);
}

.empty-line {
  margin: 0 2px;
}

.tA-card {
  background: var(--surface-1);
  border: var(--edge-w, 2px) solid var(--edge);
  border-radius: var(--r-2);
  box-shadow: var(--paper-shadow-sm);
  overflow: hidden;
  padding: 0 0 12px;
}

.tA-hd {
  display: flex;
  align-items: center;
  gap: 9px;
  padding: 11px 14px;
  border-bottom: 1px solid var(--line);
}
.tA-hd h2 {
  margin: 0;
  font: 600 12.5px/1 var(--font-sans);
  letter-spacing: .06em;
  color: var(--ink);
}
.tA-hd .hint {
  margin-left: auto;
  font-family: var(--font-mono), var(--font-sans);
  font-size: 9.5px;
  font-weight: 600;
  line-height: 1;
  color: var(--ink-faint);
}
.tA-hd .led { align-self: center; }

.tag {
  margin-left: auto;
  font-family: var(--font-mono), var(--font-sans);
  font-size: 9.5px;
  font-weight: 600;
  line-height: 1;
  letter-spacing: .02em;
  color: var(--ink-faint);
  white-space: nowrap;
}
.tag.swap {
  color: var(--warn);
}

/* 按钮：≥48px 方角（全局 `.btn` 有一条 40px 的 `min-height` 基线（!important），
   这里必须同权重抬回 48）。 */
.today-page.hygiene-staff .btn {
  min-height: 48px !important;
  border-radius: var(--r-1);
  background: transparent;
  border: var(--edge-w, 2px) solid var(--edge);
  color: var(--ink);
}
.today-page.hygiene-staff .btn:hover:not(:disabled) {
  background: var(--surface-2);
  border-color: var(--action);
  color: var(--action);
}
.today-page.hygiene-staff .btn-primary {
  background: var(--action);
  border-color: var(--action);
  color: var(--action-ink);
}
.today-page.hygiene-staff .btn-primary:hover:not(:disabled) {
  background: var(--action);
  color: var(--action-ink);
}

.acts {
  display: flex;
  gap: 8px;
  margin: 10px 14px 0;
}
.acts .btn {
  flex: 1;
  /* 这一格既可能是 `<button>`（重试）也可能是 `<router-link>`（去卫生交一项），
     link 默认带下划线，混在按钮里会像一行文字链，统一按按钮的视觉处理。 */
  text-decoration: none;
}

.tA-note {
  margin: 10px 14px 0;
  font-size: 11px;
  color: var(--warn);
}
.my-group .tA-note {
  margin: 0 2px;
}

.tA-sub {
  margin: 8px 14px 0;
  font-size: 11.5px;
  line-height: 1.65;
  color: var(--ink-dim);
}

/* ── 空态横条（≤64px，不占面板头）──────────────────────────────────── */
.empty-strip {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 10px 14px;
}
.empty-strip .strip-text {
  flex: 1;
  min-width: 0;
  margin: 0;
  font-size: 11.5px;
  line-height: 1.5;
  color: var(--ink-dim);
}
.empty-strip .strip-btn {
  flex: none;
  min-height: 48px !important;
  padding: 0 16px;
}

/* ── 待你回应：两块面板里的列表行 ───────────────────────────────────── */
.tA-card.swap {
  border-color: var(--warn);
}
.tL-list {
  list-style: none;
  margin: 10px 14px 0;
  padding: 0;
}
.tL-list li {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 7px 0;
  min-height: 56px;
  border-top: 1px solid var(--wb-ink-a08);
}
.tL-list li:first-child { border-top: 0; }
.tL-line {
  font-size: 11.5px;
  line-height: 1.65;
  color: var(--ink);
}
.tL-cancel {
  margin-left: auto;
  flex: none;
  min-height: 44px;
  padding: 0 14px;
  font-size: 12.5px;
}
.tL-row { flex-wrap: wrap; }
.tL-row .tL-line {
  flex: 1 1 100%;
  min-width: 0;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.tL-acts {
  margin-left: auto;
  flex: none;
  display: flex;
  gap: 6px;
}
.tL-acts .tL-cancel { margin-left: 0; }
.tL-note {
  flex-basis: 100%;
  font-size: 11px;
  line-height: 1.7;
  color: var(--ink-dim);
}
.tL-hint {
  margin-left: 4px;
  font-size: 11px;
  color: var(--ink-faint);
}
.tL-err {
  margin: 4px 14px 0;
  font-size: 12px;
  line-height: 1.7;
  color: var(--danger-bright);
}

/* ── 成绩：三格读数 ───────────────────────────────────────────────── */
.score-split {
  display: grid;
  grid-template-columns: repeat(3, 1fr);
  gap: 8px;
  margin: 12px 14px 0;
}
.score-split > div {
  display: flex;
  flex-direction: column;
  gap: 5px;
  padding: 9px 10px;
  border: var(--edge-w, 2px) solid var(--edge);
  border-radius: var(--r-1);
  background: var(--surface-2);
}
.score-split dt {
  font-size: 9.5px;
  letter-spacing: .12em;
  color: var(--ink-faint);
}
.score-split dd {
  margin: 0;
  font-family: var(--font-display), var(--font-sans);
  font-size: 20px;
  font-weight: 600;
  color: var(--ink);
}
.score-empty {
  margin: 12px 14px 0;
  font-family: var(--font-sans);
  font-size: 13px;
  line-height: 1.65;
  color: var(--ink-dim);
}
.score-reasons {
  margin: 12px 14px 0;
  padding-top: 10px;
  border-top: 1px solid var(--line);
}
.score-reasons-hd {
  margin: 0 0 7px;
  font-size: 9.5px;
  letter-spacing: .18em;
  color: var(--ink-faint);
}
.score-reasons ul {
  display: grid;
  gap: 6px;
  margin: 0;
  padding: 0;
  list-style: none;
}
.score-reasons li {
  display: flex;
  justify-content: space-between;
  gap: 10px;
  padding: 5px 0;
  font-size: 11.5px;
  color: var(--ink);
}
.score-reasons li span { min-width: 0; overflow-wrap: anywhere; }
.score-reasons li em {
  flex: none;
  font-style: normal;
  font-family: var(--font-mono);
  color: var(--warn);
}

/* 卡内折叠（口径 / 规则）：一行入口，点开是那几句解释。 */
.card-rules {
  margin: 8px 14px 0;
  font-size: 10.5px;
  color: var(--ink-faint);
}
.card-rules > summary {
  display: flex;
  align-items: center;
  min-height: 44px;
  cursor: pointer;
  list-style: none;
  font-size: 11px;
  color: var(--ink-dim);
}
.card-rules > summary::-webkit-details-marker { display: none; }
/* 自带的展开指示（原生 marker 被上面藏掉了）：收起 ▸、展开转成 ▾。 */
.card-rules-arrow {
  display: inline-block;
  margin-left: 4px;
  font-size: 9px;
  color: var(--ink-faint);
}
.card-rules[open] .card-rules-arrow { transform: rotate(90deg); }
.card-rules .tA-sub {
  margin: 4px 0 0;
  font-size: 10.5px;
  line-height: 1.75;
  color: var(--ink-faint);
}

/* ── 我的资料（收起成一行入口）────────────────────────────────────── */
details.tA-card.me > summary.me-sum {
  display: flex;
  align-items: center;
  gap: 9px;
  min-height: 56px;
  padding: 0 14px;
  cursor: pointer;
  list-style: none;
}
.me-sum::-webkit-details-marker { display: none; }
.me-sum-title {
  margin-right: auto;
  font: 600 12.5px/1 var(--font-sans);
  letter-spacing: .06em;
  color: var(--ink);
}
.me-sum-name {
  font-family: var(--font-mono), var(--font-sans);
  font-size: 9.5px;
  color: var(--ink-faint);
}
.me-sum-more {
  font-size: 11px;
  color: var(--action);
}

.me-body {
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding: 2px 14px 0;
}
.me-body .me-flash,
.me-body .me-meta,
.me-body .me-more,
.me-body .tA-sub,
.me-body .tL-list {
  margin: 0;
}
.me-flash {
  padding: 8px 10px;
  border-radius: var(--r-1);
  background: var(--ok-soft);
  border: var(--edge-w, 2px) solid var(--ok);
  color: var(--ok);
  font-size: 11.5px;
  font-weight: 600;
}
.me-meta {
  display: grid;
  gap: 0;
  border: var(--edge-w, 2px) solid var(--edge);
  border-radius: var(--r-1);
  background: var(--surface-2);
  overflow: hidden;
}
.me-meta > div {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 10px;
  min-height: 44px;
  padding: 8px 12px;
  border-bottom: 1px solid var(--line);
}
.me-meta > div:last-child { border-bottom: 0; }
.me-meta dt { color: var(--ink-dim); font-size: 11px; }
.me-meta dd {
  margin: 0;
  font-weight: 600;
  font-size: 12px;
  text-align: right;
  color: var(--ink);
}
.me-more { display: flex; justify-content: flex-end; }

/* ── 规则说明（折叠）──────────────────────────────────────────────── */
details.tA-foot {
  margin: 0;
  padding: 0 4px;
  font-size: 10.5px;
  color: var(--ink-faint);
  line-height: 1.75;
}
.tA-foot > summary {
  display: flex;
  align-items: center;
  min-height: 44px;
  cursor: pointer;
  list-style: none;
  font-size: 11px;
  color: var(--ink-dim);
}
.tA-foot > summary::-webkit-details-marker { display: none; }
.tA-foot .tA-sub {
  margin: 6px 0 0;
  font-size: 10.5px;
  line-height: 1.75;
  color: var(--ink-faint);
}

/* ── 你能做的事：分组 + 默认 2 行 + 整行可点 ────────────────────── */
.cap-group {
  margin: 10px 14px 0;
  font: 500 9.5px/1 var(--font-sans);
  letter-spacing: .2em;
  color: var(--ink-faint);
}
.cap-list {
  list-style: none;
  margin: 4px 14px 0;
  padding: 0;
}
.cap-row {
  position: relative;
  display: grid;
  /* 四列：记号 / 能力名 / 说明 / chevron。第 4 列显式写出（历史教训：隐式列会把
     行内入口压成竖条，见 staffCapabilityCard.test.js）。 */
  grid-template-columns: 16px 58px 1fr auto;
  align-items: center;
  gap: 7px;
  min-height: 64px;
  padding: 10px 0;
  border-top: 1px solid var(--wb-ink-a08);
}
.cap-list .cap-row:first-child { border-top: 0; }
.cap-mark {
  font-family: var(--font-mono);
  font-size: 13px;
  color: var(--ok);
}
.cap-name {
  font-size: 13px;
  font-weight: 600;
  color: var(--ink);
}
.cap-note {
  min-width: 0;
  font-size: 11.5px;
  line-height: 1.4;
  color: var(--ink-dim);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.cap-chev {
  justify-self: end;
  font-size: 16px;
  line-height: 1;
  color: var(--ink-faint);
}
/* 整行可点：透明覆盖层按钮（键盘与读屏仍是真按钮；视觉只留 chevron）。 */
.cap-go {
  position: absolute;
  inset: 0;
  width: 100%;
  padding: 0;
  border: 0;
  background: transparent;
  white-space: nowrap;
  cursor: pointer;
}
.cap-go:focus-visible {
  outline: 2px solid var(--focus-ring);
  outline-offset: -2px;
}
.cap-row.off .cap-mark { color: var(--ink-faint); }
.cap-row.off .cap-name { font-weight: 600; color: var(--ink-dim); }
.cap-row.off .cap-note { color: var(--ink-faint); }
.cap-row.off .cap-chev { opacity: .3; }

.cap-more {
  display: flex;
  align-items: center;
  justify-content: center;
  width: calc(100% - 28px);
  margin: 6px 14px 0;
  min-height: 48px;
  border: 0;
  border-top: 1px solid var(--line);
  background: transparent;
  color: var(--action);
  font: 500 11.5px/1 var(--font-sans);
  cursor: pointer;
}

/* 健康证提示（横条）：一条状态行（6px LED + 一句话），过期/临期各一色。
   危险色只做底色/边框，文字用 bright 档。 */
.today-page .hy-staff-alert.health-cert-alert {
  display: flex;
  align-items: center;
  gap: 8px;
  margin: 0;
  padding: 10px 12px;
  border: var(--edge-w, 2px) solid var(--danger);
  border-radius: var(--r-1);
  background: var(--danger-soft);
  color: var(--danger-bright);
  font-size: 11.5px;
  line-height: 1.5;
}
.today-page .hy-staff-alert.health-cert-alert::before {
  content: "";
  width: 6px;
  height: 6px;
  flex: none;
  border-radius: 50%;
  background: currentColor;
}
/* 横条右手的自助入口（2026-11）：44px 触控、描边跟着横条当前色走。
   文字用 flex:1 吃掉剩余宽度，按钮才不会被长句挤到换行。 */
.today-page .hy-staff-alert.health-cert-alert .health-cert-alert-text {
  flex: 1;
  min-width: 0;
}
.today-page .hy-staff-alert.health-cert-alert .health-cert-action {
  flex: none;
  margin-left: auto;
  min-height: 44px;
  padding: 0 12px;
  border: 1px solid currentColor;
  border-radius: var(--r-1);
  background: transparent;
  color: inherit;
  font: 600 11.5px/1 var(--font-sans);
  cursor: pointer;
}
.today-page .hy-staff-alert.health-cert-alert .health-cert-action:focus-visible {
  outline: 2px solid currentColor;
  outline-offset: 2px;
}
.today-page .hy-staff-alert.health-cert-alert.is-soon {
  background: var(--warn-soft);
  border-color: var(--warn);
  color: var(--warn);
}
</style>
