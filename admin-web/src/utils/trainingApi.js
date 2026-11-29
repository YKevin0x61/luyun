/** 培训系统的两套请求口：管理端走 api（管理 cookie），员工端走 staffRequest（员工 cookie）。 */
import { api } from '../api/client'
import { staffRequest, staffUpload } from './hygieneStaff'

const ADMIN = '/api/training/admin'

export const trainingAdminApi = {
  get: (path, options) => api.get(ADMIN + path, options),
  post: (path, body) => api.post(ADMIN + path, body),
  patch: (path, body) => api.patch(ADMIN + path, body),
  put: (path, body) => api.put(ADMIN + path, body),
  del: (path) => api.delete(ADMIN + path),
  upload: (path, formData, onProgress, options) => api.upload(ADMIN + path, formData, onProgress, options),
  downloadUrl: (path) => api.downloadUrl(ADMIN + path),
}

export const trainingStaffApi = {
  get: (path, options) => staffRequest('/api/training' + path, options),
  post: (path, body) => staffRequest('/api/training' + path, { method: 'POST', body }),
  patch: (path, body) => staffRequest('/api/training' + path, { method: 'PATCH', body }),
  del: (path) => staffRequest('/api/training' + path, { method: 'DELETE' }),
  upload: (path, formData, onProgress, options) => staffUpload('/api/training' + path, formData, onProgress, options?.timeoutMs),
}

export function errorMessage(err) {
  if (!err) return '操作失败，请稍后重试'
  return err.message || String(err)
}
