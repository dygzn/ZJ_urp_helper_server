const app = getApp();
const auth = require('../../utils/auth.js');
const request = require('../../utils/request.js');
const format = require('../../utils/format.js');
const SCHEDULE_SNAPSHOT_MS = 30_000;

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
    this.pendingRefresh = null;
    this.scheduleSnapshot = null;
    app.forgetAccountPage(this);
  },

  clearAccountData() {
    this.hasLoaded = false;
    this.pendingRefresh = null;
    this.scheduleSnapshot = null;
    this.setData({ loading: false, bound: false, errorMessage: '', updating: false, week: 1, semesterStart: '', groups: [], referenceLabel: '' });
  },

  onPullDownRefresh() {
    this.refreshSchedule().finally(() => wx.stopPullDownRefresh());
  },

  async loadInitialSchedule() {
    const context = app.beginAccountRequest(this);
    this.setData({ loading: true, errorMessage: '' });
    try {
      await auth.ensureSession();
      if (!app.isCurrentAccountRequest(this, context)) return null;
      const token = auth.getToken();
      const binding = await request({ path: '/api/wechat/account' });
      if (token !== auth.getToken()) {
        return app.isCurrentAccountRequest(this, context) ? this.loadInitialSchedule() : null;
      }
      if (!app.acceptAccountResponse(this, context, binding)) return null;
      if (!binding.bound) {
        this.clearAccountData();
        return null;
      }
      this.setData({ bound: true, loading: true });
      const response = await request({ path: '/api/wechat/schedule' });
      if (!app.isCurrentAccountRequest(this, context)) return null;
      if (token !== auth.getToken()) return this.loadInitialSchedule();
      this.showSchedule(response.data || {}, token);
      return response;
    } catch (error) {
      if (!app.isCurrentAccountRequest(this, context)) return null;
      wx.showToast({ title: (error.message || '读取课表失败，请重试').slice(0, 20), icon: 'none' });
      this.setData({
        loading: false,
        errorMessage: error.message || '读取课表失败，请重试',
      });
      return null;
    }
  },

  showSchedule(scheduleData, token) {
    const semesterStart = scheduleData.semester_start || '';
    const week = format.getCurrentWeek(semesterStart);
    app.globalData.semesterStart = semesterStart;
    this.scheduleSnapshot = { data: scheduleData, token, expiresAt: Date.now() + SCHEDULE_SNAPSHOT_MS };
    this.hasLoaded = true;
    this.setData({
      bound: true,
      loading: false,
      semesterStart,
      week,
      ...scheduleForWeek(scheduleData, week),
    });
  },

  loadWeek(week) {
    const context = app.beginAccountRequest(this);
    const targetWeek = Math.max(1, Number(week) || 1);
    const token = auth.getToken();
    const snapshot = this.scheduleSnapshot;
    if (snapshot && snapshot.token !== token) {
      this.clearAccountData();
      return this.loadInitialSchedule();
    }
    if (snapshot && Date.now() < snapshot.expiresAt && targetWeek <= 60) {
      this.setData({ week: targetWeek, loading: false, errorMessage: '', ...scheduleForWeek(snapshot.data, targetWeek) });
      return Promise.resolve(null);
    }
    this.setData({ loading: true, errorMessage: '', week: targetWeek });
    return request({ path: '/api/wechat/schedule', data: { week: targetWeek } })
      .then(response => {
        if (!app.isCurrentAccountRequest(this, context)) return null;
        if (token !== auth.getToken()) {
          this.clearAccountData();
          return this.loadInitialSchedule();
        }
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
    const token = auth.getToken();
    const refresh = {};
    this.pendingRefresh = refresh;
    const isCurrent = () => this.pendingRefresh === refresh && revision === app.globalData.bindingRevision;
    this.setData({ updating: true, errorMessage: '' });
    return request({ path: '/api/wechat/update_schedule', method: 'POST', data: {} })
      .then(response => {
        if (!isCurrent()) return null;
        if (token !== auth.getToken()) {
          this.clearAccountData();
          return this.loadInitialSchedule();
        }
        if (!response.data) return this.loadInitialSchedule();
        app.beginAccountRequest(this);
        this.showSchedule(response.data, token);
        return response;
      })
      .catch(error => {
        if (!isCurrent()) return null;
        wx.showToast({ title: (error.message || '更新课表失败，请重试').slice(0, 20), icon: 'none' });
        this.setData({
          errorMessage: error.message || '更新课表失败，请重试',
        });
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
