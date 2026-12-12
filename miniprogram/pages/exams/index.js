const app = getApp();
const auth = require('../../utils/auth.js');
const request = require('../../utils/request.js');
const format = require('../../utils/format.js');

Page({
  data: {
    loading: true,
    updating: false,
    bound: false,
    exams: [],
    errorMessage: '',
  },

  onShow() {
    app.watchAccountPage(this);
    if (!this.data.updating) return this.loadExams();
  },

  onUnload() {
    this.pendingRefresh = null;
    app.forgetAccountPage(this);
  },

  clearAccountData() {
    this.pendingRefresh = null;
    this.setData({ loading: false, bound: false, errorMessage: '', updating: false, exams: [] });
  },

  onPullDownRefresh() {
    this.refreshExams().finally(() => wx.stopPullDownRefresh());
  },

  loadExams() {
    const context = app.beginAccountRequest(this);
    this.setData({ loading: true, errorMessage: '' });
    return auth
      .ensureSession()
      .then(() => app.isCurrentAccountRequest(this, context)
        ? request({ path: '/api/wechat/account' }) : null)
      .then(binding => {
        if (!app.acceptAccountResponse(this, context, binding)) return null;
        if (!binding.bound) {
          this.setData({ loading: false, bound: false, exams: [] });
          return null;
        }
        this.setData({ bound: true, loading: true });
        return request({ path: '/api/wechat/exams' });
      })
      .then(response => {
        if (!response || !app.isCurrentAccountRequest(this, context)) return null;
        this.showExams(response);
        return response;
      })
      .catch(error => {
        if (!app.isCurrentAccountRequest(this, context)) return null;
        wx.showToast({ title: (error.message || '读取考试安排失败，请重试').slice(0, 20), icon: 'none' });
        this.setData({
          loading: false,
          errorMessage: error.message || '读取考试安排失败，请重试',
        });
        return null;
      });
  },

  showExams(response) {
    const items = response.exams || [];
    if (response.cache_stale) {
      this.setData({ loading: false, bound: true, exams: [], errorMessage: '学期已变更，请点击右上角“更新”获取本学期考试安排。' });
      return;
    }
    this.setData({
      bound: true,
      loading: false,
      exams: items.map(item => {
        const exam = format.formatExam(item);
        return Object.assign(exam, {
          displayTime: exam.time || '--',
          displayLocation: exam.location || '',
          displaySeat: exam.seat || '',
        });
      }),
    });
  },

  refreshExams() {
    if (this.data.updating) return Promise.resolve(null);
    const revision = app.globalData.bindingRevision;
    const token = auth.getToken();
    const refresh = {};
    this.pendingRefresh = refresh;
    const isCurrent = () => this.pendingRefresh === refresh && revision === app.globalData.bindingRevision;
    this.setData({ updating: true, errorMessage: '' });
    return request({ path: '/api/wechat/update_exams', method: 'POST', data: {} })
      .then(response => {
        if (!isCurrent()) return null;
        if (token !== auth.getToken()) {
          this.clearAccountData();
          return this.loadExams();
        }
        if (!Array.isArray(response.exams)) return this.loadExams();
        app.beginAccountRequest(this);
        this.showExams(response);
        return response;
      })
      .catch(error => {
        if (!isCurrent()) return null;
        wx.showToast({ title: (error.message || '更新考试安排失败，请重试').slice(0, 20), icon: 'none' });
        this.setData({ errorMessage: error.message || '更新考试安排失败，请重试' });
        return null;
      })
      .finally(() => {
        if (isCurrent()) {
          this.pendingRefresh = null;
          this.setData({ updating: false });
        }
      });
  },

  goBind() {
    app.navigateToBind();
  },
});
