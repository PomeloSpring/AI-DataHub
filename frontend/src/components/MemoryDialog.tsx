import { useTranslation } from 'react-i18next';
import {
  Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle,
} from '@/components/ui/dialog';
import { MemoryContent } from '@/pages/MemorySettings';

/**
 * 我的记忆弹窗。
 *
 * 与个人设置同口径（见 components/ProfileDialog）：顶栏用户下拉与首页账号入口
 * 原先 navigate 到 /memory，整页跳转会把用户手头的东西（问数会话、看板、建模页）
 * 整个替换掉。改成弹窗后当前页面原样留在下面，关掉即回到原处。
 *
 * 内容与路由页同源（pages/MemorySettings 的 MemoryContent），不在这里另写一套。
 * 关闭即卸载，所以每次打开都会重新拉 /memory —— 别的入口刚记住的东西不会漏看。
 */
export default function MemoryDialog({
  open,
  onOpenChange,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
}) {
  const { t } = useTranslation('workspace');
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-w-2xl">
        <DialogHeader>
          <DialogTitle>{t('memory.title')}</DialogTitle>
          <DialogDescription>{t('memory.dialogDesc')}</DialogDescription>
        </DialogHeader>
        <MemoryContent />
      </DialogContent>
    </Dialog>
  );
}
