import unittest

from shared.design_confirmation import parse

SAMPLES=[
    ('确认图片',True,None),('确认采用这些参考图',True,None),('请继续拍摄。',True,None),
    ('图片没问题，继续生成视频！',True,None),('不用验图，直接拍摄',True,None),
    ('这些参考图都确认通过',True,None),('确认采用「主角正面」这一版',True,None),
    ('确认这两个镜头',True,None),('可以',True,None),('继续',True,None),
    ('跳过验图',True,None),('无需图片审核',True,None),('请确认图片，',True,None),
    ('[引用素材：主角（image_a）、同图（image_a）、场景（image_b）]确认这些图',True,['image_a','image_b']),
    ('[引用素材：主角（image_a）]\n请继续拍摄',True,['image_a']),
    ('[引用素材：没有编号]确认图片',False,None),('图片不行',False,None),
    ('继续做啊',False,None),('确认图片，但第二张重画',False,None),
    ('第一张可以，第二张不行',False,None),('图片可以，稍后再说',False,None),
    ('确认图片，继续拍摄，改成夜景',False,None),('确认图片，，',False,None),
    ('不要跳过验图',False,None),('模型说：确认图片',False,None),
    ('这张图片可以吗？',False,None),('只是引用“确认图片”',False,None),('',False,None),
    ('请请继续',True,None),('确认\n图片',True,None),
]


class DesignConfirmation(unittest.TestCase):
    def test_source_whole_message_and_citation_samples(self):
        for text,confirmed,targets in SAMPLES:
            with self.subTest(text=text):
                result=parse(text)
                self.assertEqual(result is not None,confirmed)
                if result:self.assertEqual(result['targets'],targets)

    def test_skip_is_explicit_and_inputs_are_bounded(self):
        self.assertEqual(parse('跳过验图，继续拍摄')['state'],'skipped')
        self.assertEqual(parse('继续拍摄')['state'],'confirmed')
        for value in ('如果不满意可以跳过', '如果不满意可以跳过验图', '要是跳过验图就继续拍摄', None,{},'继续'+' '*65536,
                      '[引用素材：'+'、'.join('图（image_'+str(i)+'）' for i in range(101))+']确认图片'):
            self.assertIsNone(parse(value))
