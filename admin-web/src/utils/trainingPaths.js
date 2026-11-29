/** 培训系统的固定地址。集中一份，页面与导航都从这里取。 */

export const TRAINING_HOME_PATH = '/workbench/hr/training'
export const TRAINING_STAFF_HOME_PATH = '/workbench/staff/training'
export const TRAINING_COURSE_PATH = '/workbench/staff/training/course'
export const TRAINING_CHAPTER_PATH = '/workbench/staff/training/chapter'
export const TRAINING_EXAM_PATH = '/workbench/staff/training/exam'
export const TRAINING_VIDEOS_PATH = '/workbench/staff/training/videos'
export const TRAINING_ARCHIVE_PATH = '/workbench/staff/training/archive'

export function trainingStaffCoursePath(courseId) {
  return TRAINING_COURSE_PATH + '?id=' + encodeURIComponent(String(courseId))
}

export function trainingStaffChapterPath(courseId, chapterId) {
  return TRAINING_CHAPTER_PATH + '?id=' + encodeURIComponent(String(courseId)) + '&chapter=' + encodeURIComponent(String(chapterId))
}

export function trainingStaffExamPath(taskId) {
  return TRAINING_EXAM_PATH + '?task=' + encodeURIComponent(String(taskId))
}

export const TRAINING_ADMIN_TABS = [
  { key: 'overview', label: '总览' },
  { key: 'courses', label: '课程' },
  { key: 'questions', label: '题库' },
  { key: 'exams', label: '考试' },
  { key: 'archive', label: '档案' },
  { key: 'stats', label: '数据' },
]
