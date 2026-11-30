/**
 * 员工的「职位」显示口径：岗位（job_title，自由文本）空了就显示职级（job_rank，受控档位）。
 *
 * 为什么要有这个回退：职级/岗位拆成两列后（ADR 0166），原来只有「职位」一个格子到处显示。
 * 拆列时管理层那 7 个人的岗位被清空了（他们的旧职位文字已经是职级名），若各页各自写
 * `job_title || '—'` 就会在考勤、排班、教学、培训里一起显示成「—」。回退收在这一个函数里，
 * 新页面别再自己拼。
 */
export function employeeTitle(person) {
  if (!person) return ''
  const post = String(person.job_title || '').trim()
  if (post) return post
  return String(person.job_rank || '').trim()
}

export default employeeTitle
