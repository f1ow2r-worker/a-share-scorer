/* 一枝花智能鉴股 —— 云服务公开配置
 * 来源：workbuddy_cloud_service 的 publicConfig（endpoint 与发布域名绑死，勿手改）
 * 说明：publishableKey 仅标识应用、本身无权限（服务端做精确 Origin 校验），可放前端源码。
 * 本地（127.0.0.1 / localhost）打开时前端会自动进入「本地模式」：不做登录门槛，
 * 因为云端登录只在正式发布域名上生效（平台约束：Origin/callback 绑定）。
 */
window.WB_PUBLIC_CONFIG = {
  endpoint: "https://oneflower-stock.app.workbuddy.host",
  publishableKey: "wbpk_l31jMp3BEDbkZvOYAC5fz8_iLnuARp0dL6ty2u43W2ZxB63xnX2FurC"
};
