const app = getApp();
const auth = require('../../utils/auth.js');
const request = require('../../utils/request.js');
const format = require('../../utils/format.js');

function scheduleForWeek(data, week) {
  const reference = data.schedule_reference;
  const courses = (data.schedule || {})[String(week)] || [];
  const label = reference?.label || reference?.semester || '最新一期';
  const note = reference?.reason === 'different_semester' ? '来源为其他学期' : '上课周次未提供';
  return {
    groups: format.groupSchedule({ [week]: courses.concat(reference?.courses || []) }),
    referenceLabel: reference ? `${label} 历年课表参考（${note}）` : '',
  };
}

Page({
  data: {
    loading: true,
    updating: false,
    bound: false,
    week: 1,
    semesterStart: '',
    groups: [],
    referenceLabel: '',
    errorMessage: '',
  },

  onShow() {
    app.watchAccountPage(this);
    if (!this.hasLoaded) return this.loadInitialSchedule();
  },

  onUnload() {
    app.forgetAccountPage(this);
  },

  clearAccountData() {
    this.hasLoaded = false;
    this.setData({ loading: false, bound: false, errorMessage: '', updating: false, week: 1, semesterStart: '', groups: [], referenceLabel: '' });
  },

  onPullDownRefresh() {
    this.refreshSchedule().finally(() => wx.stopPullDownRefresh());
  },

  loadInitialSchedule() {
    const context = app.beginAccountRequest(this);
    this.setData({ loading: true, errorMessage: '' });
    return auth
      .ensureSession()
      .then(() => app.isCurrentAccountRequest(this, context)
        ? request({ path: '/api/wechat/account' }) : null)
      .then(binding => {
        if (!app.acceptAccountResponse(this, context, binding)) return null;
        if (!binding.bound) {
          this.setData({ loading: false, bound: false, groups: [], referenceLabel: '' });
          return null;
        }
        this.setData({ bound: true, loading: true });
        return request({ path: '/api/wechat/schedule' });
      })
      .then(response => {
        if (!response || !app.isCurrentAccountRequest(this, context)) return null;
        const scheduleData = response.data || {};
        const semesterStart = scheduleData.semester_start || '';
        const week = format.getCurrentWeek(semesterStart);
        app.globalData.semesterStart = semesterStart;
        this.hasLoaded = true;
        this.setData({
          loading: false,
          semesterStart,
          week,
          ...scheduleForWeek(scheduleData, week),
        });
        return response;
      })
      .catch(error => {
        if (!app.isCurrentAccountRequest(this, context)) return null;
        wx.showToast({ title: (error.message || '读取课表失败，请重试').slice(0, 20), icon: 'none' });
        this.setData({
          loading: false,
          errorMessage: error.message || '读取课表失败，请重试',
        });
        return null;
      });
  },

  loadWeek(week) {
    const context = app.beginAccountRequest(this);
    const targetWeek = Math.max(1, Number(week) || 1);
    this.setData({ loading: true, errorMessage: '', week: targetWeek });
    return request({ path: '/api/wechat/schedule', data: { week: targetWeek } })
      .then(response => {
        if (!app.isCurrentAccountRequest(this, context)) return null;
        const scheduleData = response.data || {};
        this.setData({
          loading: false,
          ...scheduleForWeek(scheduleData, targetWeek),
        });
        return response;
      })
      .catch(error => {
        if (!app.isCurrentAccountRequest(this, context)) return null;
        wx.showToast({ title: (error.message || '读取课表失败，请重试').slice(0, 20), icon: 'none' });
        this.setData({
          loading: false,
          errorMessage: error.message || '读取课表失败，请重试',
          groups: [],
        });
        return null;
      });
  },

  previousWeek() {
    if (this.data.week <= 1 || this.data.loading) return;
    this.loadWeek(this.data.week - 1);
  },

  nextWeek() {
    if (this.data.loading) return;
    this.loadWeek(this.data.week + 1);
  },

  refreshSchedule() {
    if (this.data.updating) return Promise.resolve(null);
    const revision = app.globalData.bindingRevision;
    this.setData({ updating: true, errorMessage: '' });
    return request({ path: '/api/wechat/update_schedule', method: 'POST', data: {} })
      .then(() => revision === app.globalData.bindingRevision ? this.loadInitialSchedule() : null)
      .catch(error => {
        if (revision !== app.globalData.bindingRevision) return null;
        wx.showToast({ title: (error.message || '更新课表失败，请重试').slice(0, 20), icon: 'none' });
        this.setData({
          errorMessage: error.message || '更新课表失败，请重试',
        });
        return null;
      })
      .finally(() => {
        if (revision === app.globalData.bindingRevision) this.setData({ updating: false });
      });
  },

  goBind() {
    app.navigateToBind();
  },
});
