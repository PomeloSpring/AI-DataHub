import { useTranslation } from 'react-i18next';
import {
  Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle,
} from '@/components/ui/dialog';
import { ProfileContent } from '@/pages/Profile';

/**
 * 个人设置弹窗。
 *
 * 为什么不是路由页：顶栏用户下拉与首页账号入口原先 navigate 到 /profile，
 * 整页跳转会把用户手头的东西（问数会话、看板、建模页）整个替换掉，看完设置
 * 得重新找回原来的位置。改成弹窗后当前页面原样留在下面，关掉即回到原处。
 *
 * 内容与路由页同源（pages/Profile 的 ProfileContent），不在这里另写一套。
 * 关闭即卸载（Radix 默认行为），所以每次打开都会重新拉 /users/me 与偏好 ——
 * 弹窗里保存失败或写了一半的状态不会被下一次打开带出来。
 */
export default function ProfileDialog({
  open,
  onOpenChange,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
}) {
  const { t } = useTranslation('workspace');
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      {/* 内容区是两张两列表单 + 动效卡，基准 max-w-lg 偏窄；高度由基准 max-h-[90vh] + 内部滚动兜住 */}
      <DialogContent className="max-w-2xl">
        <DialogHeader>
          <DialogTitle>{t('profile.title')}</DialogTitle>
          <DialogDescription>{t('profile.dialogDesc')}</DialogDescription>
        </DialogHeader>
        <ProfileContent />
      </DialogContent>
    </Dialog>
  );
}
